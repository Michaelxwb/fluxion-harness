# PRD：Runtime 数据库 IO 优化与 Redis 控制面

## 1. 文档控制

PRD-20261216-01 · v0.7 · 2026-12-16 · 草稿（第四轮 Review 收敛：缺失 PG 证据的过期预占复用恢复栅栏自动恢复，不泄漏容量）

生产基线（PRD 初版按 3M3R 评估，实测已修正为 4M2R）：PG 8C/16G/500GB NVMe、1 primary + 1 standby，PG 连接上限 1500；Redis 初版假设 6 节点（3 master + 3 replica）2C/4G/50GB NVMe，生产实测为 4 master + 2 replica。线上用户少，允许排空后直接升级，不做双写与兼容层。现有进程池最大 160 条连接，远低于 PG 上限 1500，连接数不是当前瓶颈；连接数缩减（PgBouncer/缩池）暂缓，不在本需求范围。

**生产实测校正（2026-12-16）**：PG 为 **PostgreSQL 15.5** 主库 + streaming/quorum standby（`max_connections=2000`、`shared_buffers≈409MB`、`work_mem=4MB`、`maintenance_work_mem=64MB`、`max_wal_size=1024MB`、`synchronous_commit=on`、`idle_in_transaction_session_timeout=0`；无 `pg_stat_statements`/无 `pg_stat_io`、`track_io_timing=off`；生产 `alembic_version=0067`，仓库 head `0070`）；Redis 为 **6.2.20 Cluster，实际 4 master + 2 replica**（206/207 有 replica，**208/211 无 replica**），全部节点 `maxmemory_policy=volatile-lfu`、`appendonly=no`、`min-replicas-to-write=0`、`maxmemory≈2.79GB`，ACL 命令/key 全通过，Lua `TIME`/`INFO server`/`SCRIPT LOAD`/`EVALSHA`/同 slot 多 key 已实测通过（EVALSHA p99≈0.89ms）。**生产 Redis 配置与拓扑不可修改**；实测详见 `build/REDIS-ENVIRONMENT.md`、`build/PG-ENVIRONMENT.md`。

## 2. 背景与目标

### 2.1 生产环境与当前链路

生产环境：

- PG：8C/16G/500GB NVMe，1 primary + 1 standby；实测版本 **15.5**，`max_connections=2000`，无 `pg_stat_statements`/`pg_stat_io`、`track_io_timing=off`，无后台日志访问权限。
- Redis：生产实测 **6.2.20 Cluster 4 master + 2 replica**（208/211 无副本），每节点 2C/4G/`maxmemory≈2.79GB`；`volatile-lfu`、无 AOF、`min-replicas-to-write=0`，**配置与拓扑不可修改**；本地/CI 已统一 `redis:6.2.20`。
- 线上用户少、流量低；允许排空后直接升级，不做双写和兼容层。连接数缩减（PgBouncer/缩池）暂缓。
- CI PostgreSQL service 已与生产对齐为 `postgres:15.5`；本地共享 `local_postgres` 暂保持 `postgres:15`（当前 15.18），需要精确复现生产计划时使用独立 `postgres:15.5` 容器/数据目录。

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

- `conversation` 在每次事件写/批次分配 `last_seq` 的同一 UPDATE 中更新 `update_time=now()`（`application/run_events.py:198, 258`、`application/event_batcher.py:431`）。`ix_conversation_tenant_user_agent_update_time` 包含 `update_time`（`infrastructure/models/runtime.py:17-23`），阻挡 HOT 更新，每个事件批次都产生索引写入、页分裂与 bloat。业务上“当前会话”排序已改用 `USER_MESSAGE.create_time`，不依赖 `update_time`（`application/channel_conversations.py:161-180`）；设计取向改为删除该无用索引并保留 `update_time` API 语义以恢复 HOT，不改变既有字段行为。
- `run_record` 租约续租（`application/async_tools/continuation_service.py:342-366`）每 20s 更新 `lease_until/heartbeat_at/update_time`；`ix_run_record_running_lease_until` 索引了 `lease_until`（`infrastructure/models/runtime.py:399-403`），每次都是非 HOT 更新 + 索引项重写，而且 `run_record` 是包含 `input_text/channel_json` 的宽行。设计取向不新建窄租约表，改为移除索引中的 `lease_until`（保留运行态部分索引 `(id) WHERE status='RUNNING'`）并设置 `fillfactor` 恢复 HOT，避免拆分执行权事实源。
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

代码 review 已足以确定上述四类结构性根因（8 副本重复轮询/缺索引扫描、模型控制面热行多事务、非 HOT 更新与重复大 JSONB、缺失索引读放大），不依赖生产采样才能成立；生产可用的 `pg_stat_*` 视图/表索引统计/慢日志用于验证占比并建立验收基线（生产无 `pg_stat_statements`/`pg_stat_io`），不作为启动阻塞项。历史容量 A/B 也证明仅调池/加 PgBouncer/加 Pod 不能解决。结合本次生产配置：

- PG 8C/16G + NVMe + 主从（实测 15.5、streaming/quorum standby）：去掉模型控制热行写与非 HOT/重复写入后，主库锁等待、WAL、索引与 vacuum 压力下降，从库回放同步减轻；连接层 PgBouncer 暂缓。生产 `pg_stat_user_tables` 已证实 `canonical_event`/`model_call_lease`/`run_continuation`/`channel_notification`/`memory_consolidation_job` 等大表 seq scan 与缺索引读放大；`RuntimeSnapshot` 1,649 行中 93.2% 重复，支持共享去重。
- Redis 实测 6.2.20 Cluster 4 master + 2 replica（208/211 无 replica，节点 2C/4G/`maxmemory≈2.79GB`）：控制面 key 体积很小，EVALSHA p99≈0.89ms，余量充足；配置不可改（`volatile-lfu`、无 AOF、`min-replicas-to-write=0`），不依赖 `WAIT`，使用 `INFO server/run_id` 守卫 + PG `model_call_evidence` 自动重建容量/窗口/UNKNOWN/租约（无 TTL 清空/无人工运维 reset），活跃 key 不带被动 TTL；208/211 无副本 master 故障按控制面不可用并自动重建记录明确 HA 边界。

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
- 最重要新发现：`execute target=draft` 的 94 次调用通过 `SqlDraftTestWorkspaceStore.guard` 在 `session.begin()` 内持 `pg_try_advisory_xact_lock` 跨越完整工具执行（包括 Console archive HTTP、workspace 生命周期与沙箱命令，单次最长 103s；94 次合计 751s ≈ 38% 总时长），等于每次 draft shell 都长期占用连接并持有事务，阻塞 vacuum horizon、放大 bloat/连接压力。必须改为 Console 权威的 PG 短事务持久占用（`control.skill_draft` 行锁 acquire/release，不跨 Shell 持 PG 事务/连接；不使用 Redis draft lease），并与 Console 删除/归档共享同一权威边界（见 FEAT-03/设计 §3.5/§3.6）。
- 该样例按前述优化后预计：PG 事务从 ~3,500 降到 ~800–1,000（降 ~72–78%）、SQL 从 ~15,000 降到 ~3,000–4,000（降 ~73–80%）；长期 draft 事务与容量/源行热锁消除；但模型 801.6s + 真实工具/沙箱命令 1095.5s 是绝对大头（96.4% wall），日志可归因的非模型/非工具服务开销约 70s，优化可将其压约 70–80%，单 Run 墙钟预计省约 50–80s（约 3–4%），主要收益在 PG IO/连接/并发尾部与吞吐。
- **2026-12-16 优化前单 Run 隔离栈基线实测**（`baseline/run_profile_baseline.py`，脚本化 0ms 模型 + 真实四单元链路，194 次主循环模型调用 + 1 次非工具调用 + 193 次工具调用；两次结果均 COMPLETED，运行 `64e9821e...` / `1a69aca4...`，详见 `baseline/current-baseline.md`）：
  - 墙钟 33.3–38.8s（上游/工具命令≈0，纯服务侧参考；宿主噪声约 ±5s）；事件 1,131（`CONTEXT_COMPACTED` 155、`MODEL_CALL_STARTED/COMPLETED` 各 194、`TOOL_CALL/_STARTED` 各 193），`model_invocation_audit` 195、`tool_call_audit` 193。
  - PG `xact_commit` 3,445–3,467 raw（扣 10s 空闲背景 3,305 net，验证了“~3,500 提交事务”量级）；但 `xact_rollback` 12,004–12,103、`BEGIN` 15.4–15.6k；`pg_stat_statements` calls 52.2–52.5k raw / 50.5k net，其中事务控制语句 ~30.9k、业务 SQL ~21.3k。**此前“~3,500 事务 / ~15,000 SQL”只对应提交型事务/业务 SQL 量级，真实 PG 负载还包括约 1.2 万只读回滚事务和大量 BEGIN/ROLLBACK，优化验收必须同时统计 commits、全部事务与业务 SQL。**
  - Runtime 分段：968 次 event persist 15.6–16.7s（平均 ~17ms/批，约占服务侧墙钟 47%）、194 次 checkpoint 1.4–1.6s、195 次 model call `total` 5.3–6.7s；主要语句为事件每批 5 个源读取/锁/更新（run_record/conversation/continuation FOR UPDATE、conversation UPDATE、run_submission FOR KEY SHARE 各 ~968）+ `canonical_event` INSERT 1,131 + 水位/翻页 SELECT ~1,938；模型控制 `model_call_lease` ~1,365、`model_capacity` ~975、审计 195/193；workspace 相关 ~1,678、checkpoint 196、draft advisory lock 94。
  - 该加速基线未覆盖 `deliver_artifact` 2 次与 240 次 egress 审计，且工具命令为 `true`（无长事务压力，最长事务仅 37–60ms）；其用途是后续优化同脚本 A/B 的操作量与服务侧墙钟对比，不改变线上 32.8 分钟墙钟估算（仍以模型 801.6s + 工具 1095.5s 为主导）。
  - **磁盘 / PG WAL / Redis 补采（Run 3 `b0ac0f77...`，同一 profile，wall 33.0s，详见 `baseline/current-baseline.md`）**：PG `blks_read` 258 net、`blks_hit` 1,091,730 net、`temp_bytes` 0、`blk_read_time` 0.44ms、`blk_write_time` 0；WAL `wal_bytes` 3.06MB、`wal_records` 26,127、`wal_write`/`wal_sync` 各 3,006（约 91 次/s），Run 中无 checkpoint；PG 容器 cgroup `rbytes` 9.55MB、`wbytes` 0（bind mount 写未计入 cgroup）。宿主 `iostat` disk0 空闲均值 5.36MB/s/248 tps → Run 均值 13.78MB/s/1,864 tps、峰值 76.16MB/s（整机含其它进程，本地非生产参考）。隔离 Redis 7.4 单节点配置 `appendonly=yes/appendfsync=everysec/maxmemory=0`：Run net 命令 1,059.9 条（raw 1,132），其中 `publish` 971 条（事件 SSE hint），CPU 净 66.84ms（≈0.20% 单核）、网络入 116KB/出 79KB、AOF 仅 +135B、无 RDB/AOF rewrite/驱逐/拒绝；隔离 DB 34 keys、used_memory 22.5MB；现有 EVAL/EVALSHA P99 156.7µs/91.1µs。初步判断 2C/4G Redis 对当前非模型控制面负载余量很大；优化后新增模型控制 Lua 命令需用同脚本复测命令数/CPU/AOF；控制 key 有界、活跃/tombstone key 不使用被动 TTL（由 Lua/leader 显式清理），不依赖 Redis 配置变更。本地 PG 15 不支持 `pg_stat_io`，生产按版本补采；以上磁盘/Redis 为本地隔离栈基线，不能替代生产节点采样与高并发压测。

#### H. 生产环境实测补充（2026-12-16）

**Redis（`scripts/probe_runtime_redis_control.py` 在 Runtime Pod 内只读实测）**

- 版本/拓扑：`6.2.20`，`cluster_state=ok`，16384 槽（4 masters 各 4096），master 为 206/207/208/211，replica 为 209→206、210→207；**208/211 无 replica**。
- 配置：`maxmemory_policy=volatile-lfu`、`appendonly=no`、`aof_enabled=0`、`appendfsync=everysec`（AOF 未开启）、`min-replicas-to-write=0`、`maxmemory=2,791,000,000`，探针时 used 3–135MB、`evicted_keys=0`、`rejected_connections=0`；**不可修改配置/拓扑**。
- 能力：`ACL` 命令/key 全通过（含 `+info`）；同 slot multi-key `EVAL`、跨 slot 拒绝、`SCRIPT LOAD` + `EVALSHA`（p50≈0.66–0.67ms、p99≈0.89ms）、Lua `redis.call('TIME')`+写（plain，Redis 6.2.20 可用）、Lua `INFO server/run_id` 全部 PASS。
- `WAIT 1`：206/207 返回 `replicas=1`（约 1.3–2.9ms），208/211 返回 0（约 300ms 超时）→ **不能做全局 per-reserve `WAIT`**，改用 `INFO server/run_id` + 控制代际/cooldown fail-closed。

**PG（`scripts/probe_runtime_pg.py` 在 Runtime Pod 内只读实测）**

- 版本/HA：PostgreSQL **15.5**，主库 + streaming/quorum standby（replay_lag≈0.4ms）；无 `pg_stat_statements`、无 `pg_stat_io`（PG15）、`track_io_timing=off`；扩展仅 `plpgsql`。
- 活动/负载：探针时 159–161 个 idle 连接、1 个 idle-in-transaction（约 2.7–4.8s）、无锁等待；采样 `xact_commit≈29–32/s`、**`xact_rollback≈140–155/s`**、blks_hit/s 1,439–14,773、tup_returned/s 1,837–178,648；累计 `xact_rollback` 是 `xact_commit` 约 4.45 倍（第一次采样）。与 `pool_pre_ping` 隐式事务、1s/5s 空转循环和缺索引 seq scan 吻合。
- 表/索引证据（第一次采样累计/直接 count 校正）：`canonical_event` 321MB、长窗 `seq_scan=2,979` / `seq_rows=585M`（短窗仍有 73/14M，约 19 万行/次）；`model_call_lease` live≈32k、seq_rows≈45M；`model_capacity`/`model_dispatch_state` 小表也被高频扫描（seq_scan 2,972/2,114）；`memory_consolidation_job` seq_scan 2,984/4.07M；`user_memory` seq_scan 78,637/0.94M；`tool_result_inbox` 83,686/1.5M；`tool_control_outbox` 82,378；`runtime_result_outbox` 61,778/1.1M；`channel_notification` 2,760/5.15M；`run_continuation` 7,963/12.9M；`run_record` 1,457/2.39M；`task_execution` 8,315/5.3M；`task_schedule` 12,454/174k。
- **`RuntimeSnapshot` 重复率**：实际非软删 1,649 行 / 112 个不同 `content_hash`，冗余 1,537 行（**93.2%**）；表 39.7MB（heap 1.8MB + idx 0.24MB + **TOAST 37.1MB**），平均约 24KB/行；重复体积估算约 35.3MB；Top hash 重复 130/94/83/82/79/67/56/53/44/43 次。`runtime_snapshot` 整行 pkey 读取短窗约 3.8k 次。
- 统计重置/重启线索：两次只读探针之间 `xact_commit` 356,870→7,599、`pg_stat_wal.records` 873,986→12,640、各表 `n_tup_*`/`n_live_tup` 重置（`runtime_snapshot` n_live_tup=1 而实际 count=1,649）；`pg_stat_database.stats_reset` 两次均为 NULL。生产无法登录后台查看 PG 日志，重启/主备切换/统计重置原因**暂不可确认**；无证据表明应用代码直接导致，探针为只读 SELECT，应用代码无重启/管理 PG 语句，负载与连接上限也无异常。后续可在 Pod 内通过 `pg_postmaster_start_time()`/`backend_start` 只读诊断继续判定；当前作为未决运维风险保留（不影响本设计 P0 优化项）。
- 迁移现状：生产 `alembic_version=0067`，仓库 head 为 `0070`，升级前需纳入 0068/0069/合并后的 0070。

### 2.3 目标与价值

目标：用 Redis 接管高频、可重建/可回压的调度态，让 PG 只保留事实、账本、执行权、最小调用执行证据与低频配置；同时消除 PG 空转扫描、重复写入与非 HOT 更新，使 PG IO 与连接占用明显下降，业务延迟与正确性不退化。已确认的关键实现取向：`RuntimeSnapshot` 按 `(tenant_id, content_hash)` 共享（生产 93.2% 重复、平均 24KB/行，支持纳入）；Run/Task 续租不新建窄表而用不含租约列的部分索引 + fillfactor 恢复 HOT；Redis 控制面在不可改配置的 6.2.20 4M2R/volatile-lfu/无 AOF 下用 `INFO server/run_id` 守卫 + **PG 最小调用执行证据自动重建 UNKNOWN/容量/窗口**，不依赖全局 `WAIT`、不通过 lease TTL 到期清空占用、不需要用户找运维；`pool_pre_ping`、缺失索引、读放大、事件批/审计/workspace/Draft Shell 长事务均为 P0；AuditBatcher 与 EventBatcher 分别实现、一起验收；性能验收为强制完成条件。

**用户可见行为、自动恢复与升级口径（v0.7 明确）**：

- **纯代码改造维度，正常路径对最终用户的功能不变**：聊天/企微/WebChat 的消息收发、流式顺序、历史、取消、终态、断线重连；Run/Skill/工具执行与副作用、产物、记忆注入；定时任务调度/重试/等待/人工交互/checkpoint 恢复/结果与通知投递；Console 权限/租户隔离/错误码/提示文案均保持原语义。事件/审计/终态事务/读路径等内部优化只改变事务边界与 SQL 形态，不改变正常路径用户可见结果。
- **故障行为单独定义、单独验收，但不需要用户找运维**：Redis 重启/切主/slot 迁移/控制态丢失/OOM/无副本节点故障、PG 异常等按 NFR-REL-01 处理。Redis 控制态丢失后由 leader 用 **READ COMMITTED** 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 短事务结束，再以新的 SQL 语句读取两个 PG 集合（open ACTIVE/UNKNOWN + SETTLED retention_until>now UNION ALL，逻辑分窗口/重放）自动重建，**无需人工 reset**；Redis 不可用或自动重建期间模型调用显式 fail-closed 可重试；**在途已续租的长调用不保证跨故障续租（初始 PG 租约过期后保守按 UNKNOWN 保留占用，后续完成证据可幂等结算），但用户无需运维即可重试/继续新对话、询问失败原因并发起新任务**（失败事实/错误码持久化在 PG）。PG 终态写入前置校验身份/状态/证据合法，SWEEP 覆盖 UNKNOWN 对账；过期 ACTIVE 无 PG evidence 时触发既有恢复流程（栅栏等待在途 reserve 事务后重查，仍缺失则按未提交绝不派发排除预占/释放容量，PG 失败/事务未结束/真实 UNKNOWN 不直接释放）；不丢事实、不超发、不产生需用户找运维的阻塞。
- **升级口径**：当前生产使用人数极少；发布前发维护通告，维护窗口内排空旧在途 Run/Task/模型调用并备份，直接升级（含 0067→0069 与合并后的 0070 迁移），升级完成后用户通过 `/new` 开启新会话即可使用；已完成历史会话/消息/审计/产物仍需可查、可重放。不做 PG↔Redis 双写/双读兼容层，回滚走镜像+备份。
- **内部可见变化的边界**：`RuntimeSnapshot` 共享会使同配置 Run 在内部/管理导出复用同一 `snapshot_id`（聊天/任务最终用户内容与权限不变；若 Console/导出契约有“每 Run snapshot_id 唯一”假设，按 Spec Delta 明确调整）；其余接口路径/DTO 业务语义不变。

## 3. 用户与场景

- US-01 平台管理员希望降低生产 PG 的 IO、锁等待与连接压力，支撑更多用户而不先扩 PG。
- US-02 聊天用户希望模型调用、流式回复、取消与历史读取的延迟和成功率不因架构调整下降。
- US-03 研发与运维希望权威边界清晰，Redis 故障、切主、进程崩溃时有确定且可验证的行为，不需要双写或兼容分支。
- US-04 聊天/任务用户希望 Redis 控制态故障恢复后无需联系运维即可继续对话、查询上次失败原因并发起新任务。

## 4. 功能需求

| ID | 需求与验收 |
|---|---|
| FEAT-01 | 模型调用的实时控制面迁到 Redis：选择/dispatch/容量/窗口/租约由同 slot Lua 原子执行，**所有 Lua 显式 KEYS**；reservation 映射存最小 routing identity，API-17/29 renew/settle ≤2 Redis RTT，内部 allocation context 1 次主要 Lua。**精简 `model_call_evidence`**（PK=call_attempt_id；含 Task actor/初始 lease_until/deadline/资源；不存 dispatch 历史/实时计数/续租历史；renew 零 PG IO）。**reserve**：配置 `FOR SHARE`+Redis RESERVE+同短事务提交证据后才发上游，失败 release_unsent/绝不发上游。**完成顺序与 PG 前置校验**：结果确定先 PG 短事务条件 `UPDATE ... WHERE tenant/attempt/owner/actor/epoch/state/证据合法 RETURNING` 写 evidence 终态/usage/retention_until 与模型审计/完成事实（同结果幂等、不同结果/非法拒绝且 PG 不变；SUCCEEDED/FAILED 需完成证据；NOT_SENT 仅 state=ACTIVE+可信未派发证据，PG/Redis UNKNOWN 不得被陈旧 ACTIVE 覆盖，PG state UNKNOWN 先于 Redis UNKNOWN；UNKNOWN→SETTLED 单调），COMMIT 后才 Redis SETTLE 且按已提交 outcome/usage；PG 失败保守保留；Redis 失败 caller 重试/崩溃由 SWEEP 对账（覆盖 ACTIVE 与 unknown:index 轮转 UNKNOWN，无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、未完成不重复 UPDATE、不按年龄释放、evidence 清理不早于核对）。**恢复栅栏**：AUTO_RECOVERING 下 leader 用 **READ COMMITTED** 事务先配置行 `FOR UPDATE` 等待在途 reserve 事务结束，**另起新 SQL 语句**（非 REPEATABLE READ/同语句 CTE）读两个 PG 集合（open ACTIVE/UNKNOWN UNION ALL SETTLED retention_until>now；一条 SQL 同语句快照、复用两个 partial index、逻辑分窗口/重放），释放锁后分批种子：仅初始 lease_until 有效恢复 ACTIVE，过期保守 UNKNOWN，replay-only 紧凑墓碑/reservation 不计容量，窗口聚合（NOT_SENT 不计），dispatch 重置；重建中 fail-closed，READY 后原子计数；不 TTL 清空/无人工 reset。**配置锁/排空分离**：所有影响 reserve 变更行锁串行；仅既有 `requires_drain` 规则排空，扩容/同目标轮换/紧急停用实时生效不被在途阻塞。**缺失证据分支**：SWEEP 过期 ACTIVE 查无 PG evidence（RESERVE 成功但 PG 回滚/崩溃、Redis 健康）时不直接释放/不标 UNKNOWN，触发既有租户恢复流程（恢复栅栏等待在途 reserve 事务并重查）；栅栏后仍无证据（未提交证据绝不允许派发）则在重建排除该预占/释放容量；PG 查询失败/事务未结束/真实 UNKNOWN 不直接释放。**管理结算（API-30）**：Console 管理员鉴权→授权审计 COMMIT（确定性 PK，绑定 tenant/actor/attempt/操作/证据摘要/override；同 action_id 内容不一致拒绝）→Runtime PG evidence 条件终态更新 COMMIT→Redis SETTLE→Console 结果审计（确定 PK 可补写）；授权失败不释放；普通 API 仍拒 UNKNOWN+NOT_SENT。attempt 保留 max(settled_at+最小保留期, deadline+结算宽限)，不得延长/超原 deadline 再预占；不做 WAIT；PG 保留配置/凭据/审计/精简证据 |
| FEAT-02 | 后台协调改用 Redis：纯维护/清理循环 leader-only；自动恢复由每租户/槽 leader 在 READ COMMITTED 恢复栅栏内执行（并发可重试恢复中）；工作领取/投递多 Pod 竞争+Pub/Sub/本地 hint+有界慢兜底；HPA 指标每 Pod 发布；SSE 追尾/取消按活跃集合批查；保留合理跨 Run 已就绪微批/串行不自等/低并发直接 flush；纯维护/清理查询匹配 partial index；**SWEEP** 合并过期 ACTIVE 与 `unknown:index` 有界轮转 UNKNOWN 批次，批量按 PK 查 PG evidence（无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG；未完成 UNKNOWN 不重复 UPDATE；不按年龄释放；有终态幂等内部对账释放；evidence 清理在必要核对后且 Redis 无待释放占用/可用时执行；过期 ACTIVE 无 PG evidence 触发既有租户恢复流程（恢复栅栏等待在途 reserve 事务后重查，仍缺失排除预占/释放容量，PG 失败/事务未结束/真实 UNKNOWN 不直接释放）），不逐 attempt 网络/PG 往返。 |
| FEAT-03 | PG 写入去放大与事务边界：事件按模型/工具/checkpoint/终态边界成组原子批写；副作用前先提交意图/前置事件（已有 ToolOperation 的异步工具维护既有 intent；同步工具沿用既有事件/结果边界，**不新增 ToolOperation**）；结果/审计/完成事件在完成边界同一事务或调用方事务原子提交；模型完成证据优先与模型审计同事务提交后 Redis SETTLE；崩溃在副作用后按既有恢复语义；delta/SSE 不延迟；**AuditBatcher 支持调用方 session/事务归属**：工具回合多 ToolCallAudit 批插到对应工具结果事务；有完成事务的 model 审计用该事务；独立/Probe 无事件事务审计由 AuditBatcher 合并已就绪请求；EgressAudit 按请求前后独立批处理；不在主事务持锁时调用 AuditBatcher；坏行隔离/稳定 ID 幂等/关闭 drain、无 Redis 审计队列/双写/补偿链、移除未接线 EgressAuditSpool。删除无用 `conversation.update_time` 索引恢复 HOT；Run/Task 续租不建窄表，running partial+fillfactor HOT，删 `TaskExecution.last_checkpoint_id`；**Draft Shell 改 Console 权威 `control.skill_draft` 专用占用字段 + 短事务行锁**，进程内不持 PG 事务/连接，占用期限覆盖获取归档/解包/workspace/执行/差异扫描/回写/释放的**绝对操作期限**（启动前检查剩余时间、超时停止执行，无高频 PG 续租），过期按 PG 时钟回收；`RuntimeSnapshot` 租户内共享完整不可变内容、full-column hash、冲突逐列校验、读路径 tenant+snapshot_id 按需列；引用创建持快照行 `FOR KEY SHARE` 到引用提交，清理 `FOR UPDATE`+三类引用（含软删行保守计入）NOT EXISTS 后物理删除；审计写入/AuditBatcher、终态合并/`append_many`、`SkillOutputArtifactRegistrar` 单事务+唯一表达式索引、workspace/产物/checkpoint/时钟折叠、删旧模型三张 live 表。 |
| FEAT-04 | PG 读取去放大与基础项：移除三服务 checkout `pool_pre_ping` 隐式事务（空闲感知池、仅 checkout 恢复不重放业务 SQL）；补齐/改写精确索引与查询（canonical_event retention+USER_MESSAGE recency、run_record claim/running、run_continuation EXISTS/拆分支、channel_notification INCLUDE+retention partial、tool_result_inbox late、memory globals、artifact 输出唯一表达式索引、删冗余 ix_runtime_snapshot_content_hash；evidence 仅 open/settled_retention 两 partial 索引，不建 lease_until/重复 reservation/无效全状态 partial）；按需列读；_tail_stop/取消批量；NotificationPublisher 单次往返顺序 SET+PUBLISH；MessageDeliveryPump/ControlDispatcher 折叠 DB 时钟且无空 cursor 双查；memory_cache 实时；生产 PG15.5 替代统计；审计表只监控不盲删。 |
| FEAT-05 | 直接升级与性能硬门禁：通告→排空→备份→直接升级（0067→0069→0070（合并迁移）：精简 evidence 索引表、Draft 占用字段、Snapshot 共享/引用保护、索引/HOT/fillfactor）；用户 `/new` 新会话、历史/审计/产物可查；不双写/双读/兼容层。**性能强制门禁（修订原则）**：单位成功请求 PG 总 IO 明显下降，主要场景吞吐/成功率/关键延迟无重复退化；原始数据/分项完整呈现，近零/噪声项单独解释，必要 evidence/锁分项局部上升计入总成本不机械判失败，低/高并发预算分别解释，Redis 故障与正常性能分开评价，不得靠少审计/事件/功能/并发掩盖；**正常 IO 预算**：配置+evidence 1 PG 短事务+1 Redis Lua、renew 0 PG+1 Lua、完成 1 PG 短事务+1 Lua、API 续租/结算 ≤2 Redis 往返；195 次调用相关 SQL 理想估算 2,535→780（约 -69.2%，仅估算，实际 A/B 复测）；同环境重复 A/B、完整脚本 P50/P95/P99、最热 master、证据 INSERT/UPDATE/清理 WAL/索引/HOT。 |

## 5. 非功能需求

- NFR-PERF-01 **强制完成条件（修订验收原则）**：同硬件、数据量、执行 profile、副本数、软件版本下重复 A/B；**单位成功请求 PG 总 IO 必须明显下降**，主要场景吞吐/成功率/关键延迟不得出现可重复退化。原始数据/各分项完整呈现：近零/噪声项单独解释；必要 evidence/配置锁导致局部分项上升计入总成本不机械判失败；低/高并发延迟预算分别解释；Redis 故障与正常性能分开评价；不得靠少审计/事件/功能/并发掩盖。**正常 IO 预算**：配置读取+evidence INSERT 1 PG 短事务+1 Redis Lua；renew 0 PG+1 Lua；完成 evidence UPDATE+模型审计/完成事实 1 PG 短事务+1 Lua；API-17/29 续租 0 PG ≤2 Redis RTT、结算 1 必要完成事务 ≤2 RTT；空闲且无过期/待对账不查 evidence 业务行；195 次调用相关 SQL 理想估算 2,535→780（-69.2% 仅估算，不等于物理 IO 同降幅，必须同 profile 复测）。采集 PG 逻辑+物理 IO/事务/SQL/WAL/长事务/证据清理周期、Runtime 指标、Redis 每调用往返/完整 RESERVE/RENEW/SETTLE P50/P95/P99/每 master 分布/同租户最热 master/UNKNOWN/SETTLED/reservation/evidence 稳态内存及对其他服务影响；覆盖 400/600/800、单 Run/50×50、真实长 Draft/Egress+产物、空闲多副本、Redis 故障、PG 断连；生产 PG15.5 用可用统计视图/慢日志，本地/staging 用 `pg_stat_statements`/`EXPLAIN (ANALYZE, BUFFERS)`。 |
- NFR-REL-01 在不可改配置的生产 Redis（6.2.20 4M2R、208/211 无副本、`volatile-lfu`、无 AOF、无全局 WAIT）下：Redis 错误/超时/OOM/重启、replica 提升、slot 迁移或控制态丢失时新 reserve fail-closed 可重试；旧调用在不可用/重建期间按本地安全期限停手。**READ COMMITTED 恢复栅栏**：leader 先配置行 `FOR UPDATE` 等待在途 reserve 短事务结束，再以新 SQL 语句读取两个 PG 集合（`state IN (ACTIVE,UNKNOWN)` UNION ALL `state=SETTLED AND retention_until > recovery_time`；一条 SQL 同语句快照、复用两 partial index、逻辑分窗口/重放；禁 REPEATABLE READ 提前快照/同语句 CTE）；仅初始 PG `lease_until` 有效恢复 ACTIVE，过期保守 UNKNOWN（不承诺已续租长调用跨故障继续），dispatch 重置；无法证明远端结束保留占用。**完成顺序与合法性**：真实结果先在 PG 提交前校验 tenant/attempt/owner/actor/epoch/state/证据合法与矛盾冲突（条件 UPDATE/RETURNING；同结果幂等、不同结果拒绝、NOT_SENT 仅 ACTIVE+可信未派发，PG UNKNOWN 先于 Redis UNKNOWN），COMMIT 后才 Redis SETTLE 按已提交 outcome/usage；Redis 失败由 caller/SWEEP 对账释放（覆盖 ACTIVE/UNKNOWN，轮转批、无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、未完成不重复 UPDATE、不按年龄释放、evidence 清理不早于必要核对；过期 ACTIVE 无 PG evidence 触发既有恢复流程，栅栏后仍缺失按未提交绝不派发排除预占/释放容量，PG 查询失败/事务未结束/真实 UNKNOWN 不直接释放）。不 TTL 清空/无需人工 reset/不超发/不重复结算/不丢乱事实；用户无需运维可重试/新对话/询问失败原因/新任务；208/211 无副本按控制面不可用并自动重建记录 HA 边界；PG 仍是 Run 执行权/准入/canonical/审计/精简证据权威。 |
- NFR-COMPAT-01 纯代码改造维度，正常路径对最终用户可见功能（收发/流式/历史/取消/终态/任务/通知/权限/工具与产物）保持不变；**配置扩容/同目标密钥轮换/紧急停用按既有 `requires_drain` 业务规则实时生效，不被新增锁/排空逻辑扩大阻塞**；内部事件组批/审计批/终态事务/索引/快照共享/读路径优化不得改变 API 业务语义或错误码。故障行为按 NFR-REL-01 单独定义：Redis 控制态恢复后用户无需运维即可重试/继续对话、询问失败原因并发起新任务（在途已续租长调用可能中断/UNKNOWN，不承诺跨故障续期）；异常审计/坏行隔离，不扩散到其他请求；批处理失败显式返回/回滚，不静默吞审计或放行未完成边界。
- NFR-ARCH-01 Redis 只承载高频调度/提示/可重建状态，不承载需要与 PG 事务原子提交的事实；所有 Redis key 布局集中在 contracts 并满足既有集群 hash tag/显式 KEYS/客户端规范，禁止双写、补偿回退与兼容读取。PG 保留最小调用执行证据用于自动重建；配置读取保持实时语义并通过 PG 行锁与 Console 管理变更串行，模型审计不丢失。

## 6. 范围与边界

权限与持久化边界（Redis 不是“只是缓存”，也不是“最终数据搬去 Redis”）：

- **PG 唯一权威/最终数据**：模型与额度配置、**模型调用最小执行证据（`model_call_evidence`）**、Agent/快照、Run/会话状态与输入、提交与幂等记录、interrupt/continuation/checkpoint、ToolOperation 与结果收件箱、canonical_event（用户消息、助手消息、工具事件、终态与历史重放）、通知/投递、artifact、memory、Draft 测试占用、所有审计（含 `model_invocation_audit`、工具/出站审计）等。用户可见结果与崩溃后恢复所需事实永远先在 PG 提交，Redis 不作为它们的缓存或唯一存储。
- **Redis 实时控制态（非缓存、不是 PG 的副本；适配现网受管 Redis 约束）**：模型调用的实时 dispatch 计数、KEY/QUOTA_GROUP 在飞与窗口计数、调用租约的当前状态/续租/结算/attempt 幂等、活跃/UNKNOWN 集合（供 Console 排空检查），以及 leader 租约、唤醒/取消提示等。生产实测 Redis 6.2.20 为 4M2R（208/211 无副本）、`volatile-lfu`、无 AOF 且配置/拓扑不可修改；删除旧 `model_capacity` / `model_dispatch_state` / `model_call_lease` 三张 live 表，不再把它们作为 PG 副本；控制态以“可失效/可自动重建”设计：活跃/tombstone key 无被动 TTL、OOM/错误 fail-closed、以 `INFO server/run_id` 变化检测重启/切主/slot 迁移，并由 leader 从 `model_call_evidence` 自动重建容量/窗口/UNKNOWN/租约；无需全局 WAIT/复制 ACK，无需人工 reset。208/211 无副本 shard 故障按控制面不可用并自动重建记录 HA 边界。
- **模型调用证据与结果不丢**：每次发出上游请求前在 PG 提交一行精简 `model_call_evidence`（PK=call_attempt_id，含 reservation_id、owner/资源身份、Task actor、workload、reserved_tokens、issued_at、初始 lease_until、deadline_at；不存 dispatch 历史/实时计数/续租历史；结算写 state/outcome/usage/retention_until，PG state UNKNOWN 先于 Redis UNKNOWN）；**真实结果先在 PG 短事务经身份/状态/证据合法性条件校验并提交终态证据+模型审计/完成边界事实，再 Redis SETTLE 按已提交 outcome/usage**；非法/矛盾结算不污染 PG；过期 ACTIVE 无 PG 证据时复用既有恢复栅栏确认未提交后排除预占（PG 失败/事务未结束/真实 UNKNOWN 不直接释放）；PG 提交失败保守保留；Redis SETTLE 失败由 caller 重试/sweep 对账 ACTIVE+UNKNOWN；Redis 丢失控制态后在 READ COMMITTED 恢复栅栏下读两 PG 集合自动重建，不需要用户找运维；证据写失败不得放行上游调用。
- **Snapshot 共享边界**：内容仍以 PG 为唯一权威，同租户按 `(tenant_id, content_hash) WHERE is_deleted=false` 共享不可变行，hash 不替代内容且覆盖全部列；写冲突逐列校验，读路径按 `(tenant_id, snapshot_id)` 只取所需列；**引用创建持有快照行 `FOR KEY SHARE` 到引用提交，清理 `FOR UPDATE` 后检查 `run_record`/`run_continuation`/`memory_consolidation_job` 三类引用（含软删引用行保守计入）均 `NOT EXISTS` 后物理删除**，并发创建/清理不破坏引用；生产实测 1,649 行→112 hash、93.2% 重复。
- **用户可见行为与升级边界**：正常路径最终用户功能不变（NFR-COMPAT-01）；故障行为按 NFR-REL-01 单独验收且自动恢复无需运维（在途长调用不承诺跨故障续租，用户可重试/新会话/新任务）；升级发布前通告、排空旧在途后直接升级，用户通过 `/new` 开启新会话，已完成历史/消息/审计/产物保持可查；不保留旧模型 live 表/PG↔Redis 双写兼容层。Draft Shell 互斥与删除权威在 Console PG，专用占用字段覆盖完整绝对操作期限及生命周期，不使用 Redis draft lease。
- **最终对话内容与运行审计的查询路径不变，仍全部查 PG**：对话历史/SSE 重放读 `runtime.canonical_event`、`runtime.conversation`、`runtime.artifact`；Run 观测与审计读 `runtime.run_record`、`runtime.runtime_snapshot`、`runtime.run_submission`、`runtime.canonical_event`、`runtime.model_invocation_audit`、`runtime.tool_call_audit`、`runtime.egress_audit` 等 PG 表。Redis 只替换模型调用的实时控制态（`model_capacity/model_dispatch_state/model_call_lease` 三张 live 表）及协调提示；Console 的额度组/凭据排空检查查 Redis 租约集合，但调用历史、用量与审计查询仍查 PG。后续即使评估 Redis Stream 承载实时增量，终态/快照/审计与历史仍以 PG 为唯一查询源，且该事项不在本需求范围。

覆盖：模型调用实时控制面（选择/容量/租约/结算/排空，显式 KEYS、run_id/自动重建、最小执行证据、配置排空行锁协议）、后台循环 leader/事件唤醒与 HPA 每 Pod 指标、SSE/取消探测、Draft Shell PG 短事务占用、AuditBatcher 与 EventBatcher、PG 的 HOT/索引/快照共享/读列/预检/事件与 workspace 事务优化、直接升级与 Spec/Console/测试/性能硬门禁同步。

排除：PgBouncer 与连接池缩容（暂缓）；Run/Task 执行权与准入计数迁出 PG；canonical 事件改为 Redis 持久化或 Redis Stream 实时流（若事件 WAL 仍需处理，另立需求）；UI 改版；新渠道/新业务能力。

## 7. 依赖与风险

生产 Redis 已实测为 6.2.20 Cluster 4M2R（208/211 无副本）、`volatile-lfu`、无 AOF、`min-replicas-to-write=0`，且平台不允许修改配置/拓扑；方案不依赖 `WAIT` 副本 ACK、不要求 `noeviction`/AOF/3M3R：用 `INFO server/run_id` 守卫 + PG `model_call_evidence` 自动重建容量/窗口/UNKNOWN/租约，不通过 TTL 清零、不需要人工 reset；活跃/tombstone key 无被动 TTL，Lua 显式 KEYS，所有 key 共享 `{tenant_id}` 同 slot；ACL 全通过（含 `+info`）；208/211 无副本 master 故障按控制面不可用/自动重建记录 HA 边界。`{tenant_id}` 单 slot 把单租户控制集中到一个 master，必须用同租户 400/600/800 压测最热 master 的 CPU/Lua 延迟/吞吐，不提前分片（避免破坏共享额度组原子性）。

补充优化项落点：AuditBatcher（事务归属/session-aware：工具回合批插到工具结果事务、有完成事务的 model 审计用该事务、独立/Probe 审计按表微批、入队前稳定 ID、低并发直接 flush、有界队列/背压、caller 等待提交、坏行隔离、关闭 drain，不建通用/Redis 审计队列，移除未接线 EgressAuditSpool）、模型完成证据+模型审计同事务先于 Redis SETTLE、终态/受理/通知/计数事务合并、`SkillOutputArtifactRegistrar` 单事务+唯一表达式索引、`memory_cache` scope version 实时、checkpoint `max(seq)`/`database_now` 折叠、读路径收尾、Snapshot 引用锁/物理删除/含软删引用保守保护、Lua 显式 KEYS 与 reservation routing 预算、配置行锁与既有 requires_drain 排空范围分离、attempt 幂等期限/原 deadline 拒绝延期、恢复栅栏/三分类（两 PG 读取集合）恢复/初始租约语义、缺失 PG 证据的过期预占恢复栅栏、管理结算先授权审计、证据精简索引与性能门禁修订。
PG 侧：生产 PG 15.5 无 `pg_stat_statements`/`pg_stat_io`、`track_io_timing=off`，验收以可用统计视图/慢日志 + 本地/staging EXPLAIN 替代；生产 0067 需连同 0068/0069 纳入升级。PG 统计计数重置根因暂不可确认作为运维风险保留。直接升级需短暂维护窗口并先排空旧在途；验证旧表删除、HOT 索引替换、Snapshot 共享/引用锁回归、精简 `model_call_evidence` 索引/`skill_draft` 占用字段迁移与回滚。最小证据写入/配置行锁/完成证据更新与审计合并会增加必要的 PG 写，必须完整呈现原始分项并由 NFR-PERF-01 证明单位成功请求 PG 总 IO 净下降且延迟/吞吐不退化。Redis 容量评估补充：SETTLED tombstone 数量 ≈ 每秒完成调用数 × 有效保留时间，PG evidence 行数 ≈ ACTIVE+UNKNOWN+保留期内 SETTLED，不能只按活跃并发估算；sweep/recovery 按批读写。

Redis 容量评估（生产实测 4 master + 2 replica，各节点 `maxmemory≈2.79GB`，探针时 used≤135MB）：模型控制每次调用约 2–3 次短 Lua 脚本（RESERVE/RENEW/SETTLE），需测完整脚本含 `INFO server` 的 P50/P95/P99（当前简单 EVALSHA p99≈0.89ms）；控制面 key 只保存容量计数、dispatch 计数、lease/索引与持久 tombstone（无被动 TTL），由 Lua/leader 经 `settled:index`/`unknown:index`/bounded `SCAN` 清理旧 `gen`；`SETTLED` 保留至 deadline+宽限后清理，`UNKNOWN` 上限+API-30 管理结算（PG 管理审计）；控制态丢失由 PG `model_call_evidence` 自动重建，不依赖手动 reset。同租户所有 key 落一个 slot，必须压测最热 master 的 CPU/Lua 延迟/吞吐；208/211 无副本故障按控制面不可用并自动重建记录。

## 8. Existing Spec Constraints

| Spec/Rule | 约束及验收 | 状态 |
|---|---|---|
| model/harness-model | 现要求容量判定只在 `ModelCapacityService`（PG 固定锁序）、PG 租约为权威；改为 Redis 实时控制面 + PG 配置/审计/最小调用证据；配置读取行锁排空协议、显式 KEYS、attempt 幂等期限、自动重建/UNKNOWN 管理结算需 Delta | 待 Spec Delta |
| time/harness-time#RULE-002 | Run/Task 租约使用 PG 时间；模型调用实时租约/窗口改用 Redis 服务端时间，需明确边界 | 待 Spec Delta |
| arch/harness-arch | 需补充 Redis 控制面边界、后台循环 leader/事件唤醒与容量口径 | 待 Spec Delta |
| persistence/harness-data | 需补充 `model_call_evidence` 最小证据表、模型 live 表下线、Draft 测试占用字段/Console 权威短事务、快照共享/引用锁、partial/表达式索引约束 | 待 Spec Delta |
| snapshot/harness-snapshot#RULE-snapshot-001 | 快照冻结内容仍完整保存，按 `(tenant_id, content_hash) WHERE is_deleted=false` 共享只读不可变行、hash 不替代内容；读路径按 tenant+snapshot_id 归属；保留清理按 Run/Continuation/MemoryJob 引用保护，“随 Execution 释放”改为最后引用释放；生产 93.2% 重复率支持共享（详见设计 v0.7 §3.5） | 待 Spec Delta |
| test/harness-test#RULE-test-001 | 真实 PG（PG15.5 无 stats 扩展，CI 15.5）/Redis 6.2.20/HTTP 验证模型控制（显式 KEYS/routing 往返、无 WAIT、run_id、READ COMMITTED 恢复栅栏/两 PG 读取集合、PG 终态前置校验、ACTIVE/UNKNOWN 对账、管理结算顺序/action 绑定、正常 IO 预算）；性能强制门禁（单位成功请求总 IO 降、吞吐/成功率/关键延迟无重复退化、原始数据/分项完整、近零/噪声解释、Redis 故障与正常性能分开）；Snapshot 引用锁/迁移预检、Draft 短事务占用、AuditBatcher 纳入 | 待 Spec Delta |
| model/harness-model Conventions | 旧 `ModelCapacityService` PG 固定锁序/`runtime.model_call_lease` 排空表述改为 Redis Lua+显式 KEYS/routing+`run_id`+READ COMMITTED 恢复栅栏/两 PG 读取集合/PG 终态前置校验/完成顺序/UNKNOWN 对账+既有 `requires_drain` 分离+管理 settlement 顺序/绑定 | 待 Spec Delta |
| persistence/harness-data | 补充精简 `model_call_evidence`（PK=call_attempt_id/open+settled_retention 两 partial index；无 lease_until/重复 reservation/无效全状态 partial）、模型 live 表下线、Draft 专用占用字段/Console 短事务、快照共享/引用锁/物理删除、partial/表达式索引；不新建 Run/Task 窄租约表 | 待 Spec Delta |
| worker/harness-worker | Task/Run 执行权与 PG 租约仍权威（窄表不做，保留字段+HOT 索引）；模型调用实时租约迁 Redis + Task 最小证据/自动重建、事件/checkpoint 边界崩溃语义与 HPA 每 Pod 指标需 Delta | 待 Spec Delta |
