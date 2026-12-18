---
design_template: full
---

# Runtime PG IO 优化与 Redis 控制面 · 后端设计

## 1. 文档控制

- 2026-12-16 · v0.7 设计评审稿（第四轮 Review 收敛：缺失 PG 证据的过期 ACTIVE 预占复用恢复栅栏自动恢复，不泄漏容量） · [PRD](runtime-pg-io-reduction.prd.md) · [基线实测](baseline/current-baseline.md)
- 生产实测记录：`build/REDIS-ENVIRONMENT.md`、`build/PG-ENVIRONMENT.md`（工作区根 `build/`）
- 本需求为单域后端/运行时基础设施变更，**不改变 Console 前端界面与交互**，因此不另写 frontend design；人类验收步骤见同目录 `runtime-pg-io-reduction.scenarios.md`。

### 1.1 责任人

| 角色 | 责任 |
|---|---|
| 开发负责人 | Runtime / Worker / Console 后端、迁移、基线脚本与 Spec Delta |
| 测试负责人 | 真实 PG/Redis 集成验收、容量阶梯回归、故障与迁移场景 |
| 运维/平台 | 生产 Redis 拓扑与持久化/淘汰策略确认、发布排空、备份回滚、节点 IO 采样 |

### 1.2 修订历史

| 版本 | 日期 | 变更 |
|---|---|---|
| v0.1 | 2026-12-16 | 基于 PRD 与当前代码调查完成初稿 |
| v0.2 | 2026-12-16 | 对齐生产 PG/Redis 实测：Redis 实际为 6.2.20 Cluster 4M2R、`volatile-lfu`、无 AOF 且禁止改配置，移除全局 `WAIT 1`，改用 Lua `INFO server/run_id` + 冷却；移除 `run_lease`/`task_execution_lease` 窄表改为保持 HOT 的索引/fillfactor；补全 `RuntimeSnapshot` 共享方案（生产 1,649 行 / 112 个 hash，重复率 93.2%）及归属校验、引用清理、迁移；明确 `pool_pre_ping`、HPA 每 Pod 指标、索引/读路径补全与验收口径 |

| v0.3 | 2026-12-16 | 明确正常路径最终用户可见功能不变、故障行为单独定义、升级通告/排空/新会话口径与代码质量要求；补全遗漏项方案与设计（事件/TaskEvent 组边界协议、AuditBatcher 微批与坏行隔离、终态/受理/通知/计数 SQL 合并、输出产物单事务+唯一表达式索引、memory scope 实时、checkpoint/时钟往返折叠、Redis 持久 tombstone+清理索引/UNKNOWN 管理结算/gen 清理/租户枚举、精确索引与查询改写、读路径收尾与审计膨胀监控） |
| v0.4 | 2026-12-16 | 按 Review 对齐：Redis 控制态丢失改为 PG `model_call_evidence` 最小执行证据 + leader 自动重建容量/RPM/TPM/UNKNOWN/租约（无 TTL 清空、无需运维 reset）；Draft Shell 改为 Console 权威 PG 短事务占用（移除 Redis draft lease，修复 volatile-lfu TTL 淘汰/跨服务互斥风险）；补全配置行锁排空协议、Lua 显式 KEYS、attempt 幂等期限、事件副作用崩溃语义、Snapshot 引用锁、管理结算审计、AuditBatcher 稳定 ID/低并发 flush/分表；性能验收升为强制完成门禁与 Redis 最热 master/单租户热点指标；升级用户入口 `/new` |
| v0.5 | 2026-12-16 | 第二轮 Review 修正：PG-14 恢复栅栏等待在途 reserve 事务并一致快照/三集合恢复；PG-15 Redis-only renew 下仅初始 PG 租约仍有效恢复 ACTIVE，过期保守 UNKNOWN（不承诺跨故障续租）；PG-16 完成证据+模型审计先 PG 提交再 Redis SETTLE，Redis 失败由 caller/sweep 证据对账释放；PG-17 证据补 Task actor/必要字段、dispatch 可重置；PG-18 恢复包含 replay 期 SETTLED；PG-19 AuditBatcher session/事务归属与同步工具不新增 ToolOperation；PG-20 配置行锁保留但仅既有 requires_drain 规则排空；PG-21 管理结算先落授权审计；PG-22 evidence 精简字段/索引/写成本门禁；PG-23 reservation routing 映射与 Redis 往返预算；PG-24 Draft 绝对操作期限/文档清理/容量估计/性能门禁原则 |
| v0.6 | 2026-12-16 | 第三轮 Review 收敛：PG-25 恢复栅栏明确 READ COMMITTED、配置行 FOR UPDATE 完成后使用新 SQL 语句取证据快照（禁 REPEATABLE READ/同语句 CTE）；PG-26 SWEEP 纳入 unknown:index 轮转对账、无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、未完成 UNKNOWN 不重复 UPDATE、不按年龄释放、清理不得早于核对；PG-27 PG evidence 终态提交前校验租户/attempt/actor/owner/epoch/状态/证据合法性并条件 UPDATE/RETURNING，禁止非法/矛盾结算污染持久证据，保护 Redis UNKNOWN/PG ACTIVE 下 NOT_SENT；PG-28 管理结算统一授权审计→PG evidence 终态→Redis SETTLE→结果审计，同 action_id 绑定目标/actor/授权内容；PG-29 逻辑三分类用两个 PG 读取集合 UNION ALL 一条 SQL 复用两 partial index；正常 IO 预算与 195 场景估算；清理文档尾空行 |
| v0.7 | 2026-12-16 | 第四轮 Review 补齐故障分支：SWEEP 发现过期 ACTIVE 在 PG evidence 中不存在（RESERVE 成功但 PG 事务回滚/进程崩溃、Redis 健康不触发重建）时不直接释放/不转 UNKNOWN，触发既有租户恢复流程（AUTO_RECOVERING+READ COMMITTED 配置行栅栏等待在途 reserve 事务并重查）；栅栏后仍无证据（未提交证据绝不允许派发）则在重建中排除该预占/释放容量；PG 查询失败/事务未结束/真实 UNKNOWN 均不直接释放；不新增表/索引/后台任务/正常路径 IO；E-05 扩展两对照分支 |
| v0.8 | 2026-12-16 | 补充 500 执行槽位容量口径（未来 Runtime 副本扩展）：现有每 30 秒 sweep 内以 `MAX_BATCH_CLEANUP` 为批循环排空到期 tombstone 与 PG evidence（不新增定时器/时间预算/终态提前删除/TTL），并在 RESERVE 前增加 `model_control_max_retained_attempts` 保留量硬上限/可重试背压，保证快速失败风暴或副本扩容下 Redis 不超 maxmemory；容量评估按最新生产只读探针 `build/REDIS-ENVIRONMENT.md` 的 4M2R/6 节点 2C/4G/50GB NVMe（每 master maxmemory 2,791,000,000；原稿 3M3R 与探针冲突已纠正），单 master maxmemory 以实际 `INFO memory` 为准（详见 §3.5） |
| v0.9 | 2026-12-16 | 按 GPT Review 收敛 TASK-019：Pg-first 条件批删→Redis Lua 最终校验清理→低频 PG 兜底（P1-01）；Redis 服务端 TIME 按 score 筛到期、空闲零 PG/零 lease 读（P1-02）；确定性 reservation ID 收敛 contracts、避免重复 HGETALL、条件 DELETE RETURNING、清理与 ACTIVE/UNKNOWN 轮转分离（P1-03）；500k 仅候选默认值、执行真实数据校准、单租户上限边界（P1-04）；127/128/129、8192/8193、持续 50/122/s、风暴上限/结算与在线负载专项验证（P1-05）；TASK-019 内含最终真实 A/B 复测、不新增 TASK-020/不改历史基线（P1-06）；Redis 恢复有界内存、持续 leader 围栏与接近上限故障测试（P0-01）；CODE-R01 续租后重放、R02 过期 ACTIVE 不可 REUSE、R03 evidence 正常路径 6→2 SQL；B-01 扩主动清理/恢复专项；拓扑统一以最新探针 4M2R 为准（P2-01/02） |
| v0.10 | 2026-12-16 | 重开 TASK-016 补充设计（不新增 TASK-020）：RuntimeWakeupHint 改为封闭 topic 定向唤醒（continuation/late_results/control/delivery/memory），只在对应 durable writer commit 点 arm，去除 canonical event 通用 arm；本地按 topic 维护 waiter、Redis 单 Pub/Sub 连接携带 topic、提交合并 pending topics；非 leader skip 日志降噪；保留慢轮询兜底且不建持久队列/通用 WakeupBus；修复后以 1000×1 压测验证 wake 风暴/后台 SQL/延迟恢复 |
| v0.11 | 2026-12-16 | 第二轮 Review 修复（TASK-016/TASK-019）：memory 维护节拍与 memory hint 工作领取分离、job 提示不触发 leader/expiry；WakeHint 仅最外层提交发布、嵌套 SAVEPOINT 不提前发布、回滚/复用/并发 pending 语义与 tool_result_receipts/continuation_service 等真实写入点；清理 PG DELETE 未命中按批量分类（非到期/ACTIVE/UNKNOWN 不删 Redis）；恢复改为配置栅栏短事务释放后单条 UNION ALL 服务端游标一致快照，禁止固定 recovery_time 多次 READ COMMITTED 分页；REBUILD_BEGIN/SEED/FINISH/clear Lua 内原子 leader 校验、SEED 围栏与完整性（容量写入由 v0.12 改为绝对值 HSET 幂等）、FINISH 校验种子完整；最终门禁绑定本轮源码身份与完整场景（含 1000×1 唤醒/后台 SQL） |
| v0.12 | 2026-12-17 | 第三轮 Review 修正（TASK-019）：恢复容量改为按资源聚合后绝对值 HSET（消除 redis-py 隐式重试/重复执行导致 HINCRBY 累加，不改全局 retry 配置、不建批次去重表；更正 v0.11 的 SEED 不确定放弃策略），保留 Lua 内实际 leader/gen/recovery_id 围栏与 FINISH 完整性检查；明确恢复读取游标事务与过期 ACTIVE 条件更新短事务分离（PG-first UNKNOWN 提交后才写 Redis，未命中批量核实最新状态，第二条连接仅异常分支使用并纳入恢复压测）；补充低成本确定性 IO/唤醒不变量测试 |

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|---|---|
| 模块名称 | Runtime PG IO 优化与 Redis 控制面 |
| 模块ID | MOD-RUNTIME-PGIO-001 |
| 所属系统 | fluxion-harness（Console / Agent Runtime / Agent Worker / Redis / PostgreSQL） |
| 需求类型 | 性能优化 / 架构演进 |
| 核心目标 | 用 Redis 承载模型调用实时控制面与调度提示，消除 PG 热行写、逐事件/逐审计短事务和重复读扫描；PG 继续作为业务事实、配置、审计与执行权的唯一权威 |

### 2.2 痛点与价值

| 维度 | 内容 |
|---|---|
| 目标用户 | 平台管理员、聊天用户、定时任务用户、研发与运维人员 |
| 当前问题 | 优化前隔离栈单 Run 基线（Run 3，0ms 模型 + 193 次工具）：PG `xact_commit` 约 3.3k net、`xact_rollback` 约 12k、`BEGIN` 约 15.5k；`pg_stat_statements` calls 约 50.5k net，其中业务 SQL 约 20.9k；968 次 event persist 占 15.6–16.7s；模型控制每次调用多事务读写 `model_dispatch_state/model_capacity/model_call_lease`；workspace 生命周期 5 个短事务；draft guard 把 PG 事务/连接跨整个沙箱命令持有（生产样例 94 次合计 751s）；Runtime/Worker 多副本重复轮询与缺少匹配 partial index。 |
| 生产实测补充（2026-12-16） | **Redis**：6.2.20 Cluster，实际 **4 master + 2 replica**（206/207 有 replica，208/211 无 replica），`cluster_state=ok`、16384 槽；全部节点 `maxmemory_policy=volatile-lfu`、`appendonly=no`、`min-replicas-to-write=0`，**配置与拓扑不可修改**；ACL 命令/key 全通过；同 slot multi-key EVAL、Lua `TIME`+写、Lua `INFO server/run_id` 全部通过；EVALSHA p99≈0.89ms；`WAIT 1` 仅 206/207 可用（约 1.3–2.9ms），208/211 返回 0（约 300ms 超时）。**PG**：15.5 主库 + streaming/quorum standby；无 `pg_stat_statements`/`pg_stat_io`，`track_io_timing=off`；空闲采样 `xact_commit≈32/s`、`xact_rollback≈155/s`、`tup_returned≈178k/s`；`canonical_event` 321MB（seq_scan 2,979 / seq_rows 585M）；`model_call_lease` live≈32k（seq_rows 45M）；`runtime_snapshot` 39.7MB / 1,649 行，仅 112 个 `content_hash`（**93.2% 重复**，平均约 24KB/行，TOAST 37MB）；生产 `alembic_version=0067`，仓库 head 为 `0070`（详见 `build/REDIS-ENVIRONMENT.md`、`build/PG-ENVIRONMENT.md`）。 |
| 业务影响 | 单 Run 真实线上耗时中模型 + 真实工具占 96.4%，PG 侧不是唯一墙钟瓶颈；但 PG 写放大、行锁 convoy、长事务与连接占用会降低并发吞吐、P95 尾延迟、vacuum 效率和主从回放余量。 |
| 预期价值 | 模型实时控制从 PG 热行写迁到同 slot Redis Lua；PG 只保留配置/审计/事实；事件、checkpoint、审计、workspace 生命周期去放大；后台维护单 leader + 事件唤醒；保持功能、顺序、审计与 fail-closed 正确性不退化，并可在同硬件同脚本上量化前后变化。 |

**用户故事**

| 编号 | 用户故事 | 优先级 |
|---|---|---|
| US-01 | 平台管理员希望降低生产 PG 的 IO、锁等待与连接压力，支撑更多用户而不先扩 PG | P0 |
| US-02 | 聊天用户希望模型调用、流式回复、取消与历史读取的延迟和成功率不因架构调整下降 | P0 |
| US-03 | 研发与运维希望权威边界清晰，Redis 故障、切主、进程崩溃时有确定且可验证的行为，不需要双写或兼容分支 | P0 |

### 2.3 功能方案

#### 2.3.1 功能清单

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源 |
|---|---|---|---|---|
| FEAT-01 | 模型调用实时控制面迁 Redis Lua + 最小执行证据/恢复栅栏 | 同租户 hash tag 下选择/dispatch/容量/租约由 Lua 原子执行；所有脚本显式 KEYS+routing 预算；精简 `model_call_evidence`（PK=call_attempt_id，含 Task actor/初始 lease_until/deadline/资源；不存 dispatch 历史/实时计数/续租；renew 零 PG IO）；reserve 配置 `FOR SHARE`+Redis RESERVE+同事务提交证据后才发上游（失败 release_unsent/不发上游）。**完成顺序与 PG 前置约束**：真实结果先 PG 条件更新 evidence 终态+模型审计/完成事实（`UPDATE ... WHERE tenant/attempt/owner/actor/epoch/状态/证据合法 RETURNING`，支持幂等相同结果、拒绝矛盾结果；SUCCEEDED/FAILED 需完成证据；NOT_SENT 仅 state=ACTIVE+可信未派发证据，PG UNKNOWN/Redis UNKNOWN 不得被陈旧 ACTIVE 覆盖；UNKNOWN→SETTLED 单调），COMMIT 后才 Redis SETTLE（按已提交 outcome/usage idempotent）；PG 失败保守保留；Redis 失败 caller 重试、崩溃由 SWEEP 对账。**恢复栅栏（PG-25/29）**：`AUTO_RECOVERING`→leader 用 **READ COMMITTED** 事务：先按固定顺序配置行 `FOR UPDATE` 等待在途 reserve 短事务结束，随后**另起一条 SQL** 用该语句快照读取两个 PG 集合（open ACTIVE/UNKNOWN；`SETTLED AND retention_until > recovery_time`，UNION ALL 一条 SQL，复用两 partial index；逻辑分窗口/重放两类），不合并加锁与查询同语句/CTE、不用 REPEATABLE READ；释放 PG 锁后分批种子：仅初始 lease_until 有效恢复 ACTIVE，过期/未知 UNKNOWN，窗口按证据聚合，replay-only 仅紧凑墓碑/reservation 映射，dispatch 重置；**PG 证据 UNKNOWN 标记先于 Redis UNKNOWN（sweep/mark/恢复），未迁移则 fail-closed**；重建中 fail-closed，READY 后新 reserve 原子计数；无 TTL 清空/无人工 reset。**SWEEP（PG-26）**：已过期 ACTIVE + `unknown:index` 有界轮转 UNKNOWN 合并批次，批量按 PK 查 PG evidence；有终态幂等内部对账释放（NOT_SENT 仅受信证据），无终态保守保留；无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG；未完成 UNKNOWN 不重复 UPDATE；不按年龄释放；evidence 清理不得先于必要核对（Redis 仍 ACTIVE/UNKNOWN 或不可用则跳过清理）。**缺失证据分支（v0.7）**：SWEEP 过期 ACTIVE 按 PK 查 PG evidence 不存在时，不直接释放/不直接标 UNKNOWN；触发既有租户恢复流程（置 AUTO_RECOVERING + leader 同一 READ COMMITTED 恢复栅栏等待在途 reserve 事务结束并重查）；栅栏后仍无证据（未提交证据绝不允许派发）则在重建中排除该预占/释放容量；PG 查询失败、事务尚未结束、证据存在（含真实 UNKNOWN）均不直接释放。**管理结算（PG-28）**：Console 授权审计 COMMIT（action_id 幂等且绑定 tenant/actor/attempt/操作/证据摘要/override）→Runtime PG 证据终态条件更新 COMMIT→Redis SETTLE→Console 结果审计；授权不一致拒绝；普通 API 拒 UNKNOWN+NOT_SENT。配置锁与既有 requires_drain 分离；attempt 原期限不可延长/超期拒绝；不做 WAIT；PG 保留配置/凭据/审计/精简证据 | P0 | US-01/US-04 |
| FEAT-02 | 后台协调、自动恢复与追尾 | 纯维护/清理循环 leader-only；自动恢复 READ COMMITTED 栅栏+两 PG 读取集合+分批种子；工作领取/投递多 Pod 竞争+Pub/Sub/本地 hint+有界慢兜底；HPA 每 Pod 发布；SSE `_tail_stop`/取消按活跃集合批量查；保留跨 Run 已就绪微批、串行组不自等、低并发直接 flush；纯维护/清理查询匹配 partial index；`SWEEP_EXPIRED` 同时处理过期 ACTIVE 与 unknown:index 轮转 UNKNOWN（有界批次、无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、未完成不重复 UPDATE、不按年龄释放、批量证据核对）；evidence 清理在核对后且 Redis 无待释放占用时执行；不逐 attempt 网络/PG 往返；**过期 ACTIVE 无 PG evidence 时触发既有租户恢复流程（恢复栅栏重查后仍缺失则按未提交绝不派发排除预占/释放容量；PG 失败/事务未结束/真实 UNKNOWN 不直接释放）** | P0 | US-01/US-02 |
| FEAT-03 | PG 写入去放大与事务边界 | 事件按模型/工具/checkpoint/终态边界成组原子批写；副作用前意图/前置事件（仅已有 ToolOperation 异步工具维护 intent，同步工具不新增 ToolOperation）；完成边界结果/审计/事件按调用方事务原子提交；模型完成证据+模型审计同事务先 PG 提交再 Redis SETTLE；崩溃后既有恢复语义；delta/SSE 不延迟；AuditBatcher session-aware（工具回合批插工具结果事务、有完成事务 model 审计用该事务、独立/Probe 同表合并、Egress 独立批处理；主事务持锁不等 AuditBatcher；稳定 ID/重试复用、低并发直接 flush、有界背压、坏行隔离、关闭 drain、无 Redis 队列/双写/补偿链、移除未接线 EgressAuditSpool）；删 `conversation.update_time` 索引恢复 HOT；Run/Task 续租不建窄表 running partial+fillfactor HOT，删 `last_checkpoint_id`；Draft Console `control.skill_draft` 专用占用字段+短事务行锁，占用覆盖获取归档/解包/workspace/执行/差异/回写/释放的绝对操作期限（启动前查剩余、超时停止、无高频 PG 续租）；Snapshot 共享 full-column hash、引用 `FOR KEY SHARE`、清理 `FOR UPDATE`+三类引用含软删保守 `NOT EXISTS` 后物理删除；产物/workspace/checkpoint/终态 SQL 合并；删旧三张 live 表 | P0 | US-01 |
| FEAT-04 | PG 读取去放大与基础项 | 去三服务 checkout `pool_pre_ping` 隐式事务（空闲感知池、checkout 恢复不重放业务 SQL）；补齐/改写精确索引与查询（canonical_event retention+USER_MESSAGE recency、run_record claim/running、run_continuation EXISTS/拆分支、channel_notification INCLUDE+retention partial、tool_result_inbox late、memory globals、artifact 输出唯一表达式索引、删冗余 ix_runtime_snapshot_content_hash；evidence 仅 open/settled_retention 两 partial 索引，不建 lease_until/重复 reservation/无效全状态 partial）；按需列读；_tail_stop/取消批量；NotificationPublisher 单次往返顺序 SET+PUBLISH；MessageDeliveryPump/ControlDispatcher 折叠 DB 时钟且无空 cursor 双查；memory_cache 实时；生产 PG15.5 替代统计；审计表只监控不盲删 | P0 | US-01/US-02 |
| FEAT-05 | 直接升级与性能硬门禁 | 通告→排空→备份→直接升级（0067→0069→0070（合并迁移）：精简 evidence 索引表、Draft 占用字段、Snapshot 共享/引用保护、索引/HOT/fillfactor）；用户 `/new` 新会话、历史/审计/产物可查；不双写/双读/兼容层。**性能强制门禁（修订原则）**：单位成功请求 PG 总 IO 明显下降，主要场景吞吐/成功率/关键延迟无重复退化；原始数据/分项完整呈现，近零/噪声项单独解释，必要 evidence/锁分项局部上升计入总成本不机械判失败，低/高并发预算分别解释，Redis 故障与正常性能分开评价，不得靠少审计/事件/功能/并发掩盖；正常 IO 预算：配置+evidence 1 PG 短事务+1 Redis Lua、renew 0 PG+1 Lua、完成 1 PG 短事务+1 Lua、API 续租/结算 ≤2 Redis 往返；195 次模型调用相关 SQL 理想估算 2,535→780（约 -69.2%，仅估算，实际以 A/B 复测）；同环境重复 A/B、完整脚本 P50/P95/P99、最热 master、证据 INSERT/UPDATE/清理 WAL/索引/HOT | P0 | US-03 |

#### 2.3.2 字段与键约束

- Redis key 名称、租户 hash tag、字段编码和版本前缀全部集中在 `packages/contracts/src/muad_contracts/model_control.py`（`muad_contracts.model_control`），业务代码不得手拼前缀或 key 名；所有模型控制 key 必须共享 `{tenant_id}` 字面 hash tag，保证集群下多 key Lua 同 slot。
- Redis 控制值只能包含容量计数、lease 状态/epoch/owner/目标任务身份、时间戳、token 预留等控制信息；**禁止**写入 `api_key`、`base_url`、Credential/Session token、消息正文或任何不可重建业务事实。
- PG 新/改表遵守 `harness-data` 的 `StandardColumnsMixin`、`is_deleted=false` partial 唯一与同 Owner 物理外键；不新建 `run_lease`/`task_execution_lease`；`runtime_snapshot` 的共享唯一键、归属字段与引用保留约束在 §3.5 列出。

### 2.4 范围与边界

| 类别 | 内容 |
|---|---|
| 范围（In Scope） | 模型选择/容量/租约/结算/排空面的 Redis Lua 控制面（Run、Memory/学习后台、Probe、Task Worker）；模型配置读取与模型审计的 PG 读/写优化；Runtime/Worker 事件、checkpoint、审计、workspace 生命周期、draft guard；Run/Task 后台循环 leader/事件唤醒/取消/SSE 追尾；PG 索引/快照/连接池/读路径去放大；直接升级迁移与 Spec/测试/基线同步 |
| 非范围（Out of Scope） | PgBouncer、连接池缩容；Run/Task 执行权/准入计数迁出 PG；canonical 事件改为 Redis Stream 或 Redis 持久化；Console 前端 UI/交互改版；新模型协议、新渠道、新业务功能；Redis 服务端配置修改；IM 渠道接入/渠道适配器/消息投递协议与确认语义改版（`apps/im-gateway`、`apps/im-connector`、`packages/im-core`、`im/harness-im` 不在改动范围，仅共享 Runtime/Worker 执行链路需做回归验证） |
| 前置假设 | 生产 Redis 实测为 6.2.20 Cluster **4 master + 2 replica**（208/211 无 replica），`volatile-lfu`、无 AOF、`min-replicas-to-write=0`，**不可修改配置/拓扑**；ACL 全通过（含 `+info`）；Lua `TIME`/`INFO server`/`SCRIPT LOAD`/`EVALSHA` 与同 slot 多 key 已实测通过；允许维护窗口排空后直接升级；低流量/少租户场景 `{tenant_id}` 单 slot 可接受；生产 PG 15.5（无 `pg_stat_statements`/`pg_stat_io`），生产迁移版本 0067 需与 0068/0069 一并纳入升级计划 |
| 有意妥协 / 技术债 | 单租户控制面集中在同一 master（`{tenant_id}` slot 扩展边界）；208/211 无 replica，这两个 shard 故障时控制面只能不可用/fail-closed，无切主 HA，作为生产拓扑约束记录；`volatile-lfu`+无 AOF 下活跃控制 key 全部无 TTL、显式清理，OOM/控制错误 fail-closed，重启/切主靠 `run_id` 检测后从 PG 证据自动重建（不承诺复制 ACK 零丢失）；旧模型 live 表不热迁移、随升级删除；不保留旧表只读 fallback |

**用户可见行为、自动恢复与升级口径（v0.7 明确）**

- **纯代码改造维度，正常路径对最终用户的功能不变**：聊天/企微/WebChat 的消息收发、流式顺序、历史、取消、终态、断线重连；Run/Skill/工具执行与副作用、产物、记忆注入；定时任务调度/重试/等待/人工交互/checkpoint 恢复/结果与通知投递；Console 权限/租户隔离/错误码/提示文案均保持原语义。事件/审计/终态事务/索引/快照共享/读路径等内部优化只改变事务边界与 SQL/Redis 形态，不改变正常路径用户可见结果与 API 业务语义。
- **故障行为单独定义，但自动恢复无需用户找运维**：Redis 不可用/`run_id` 变化/切主/重启/无副本节点故障/控制态丢失/OOM/READONLY/CLUSTERDOWN、PG 事务失败、迁移中断等按 NFR-REL-01 与 §3.7 失败矩阵处理：Redis 不可用/自动重建期间模型调用 fail-closed 可重试；恢复由 leader 在 PG 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 短事务结束后，从 PG 最小证据三分类（两 PG 读取集合）重建（ACTIVE/UNKNOWN、窗口内 SETTLED、replay 期 SETTLED）；**仅初始 lease_until 仍有效的 ACTIVE 恢复 ACTIVE，初始租约过期但 deadline 未到保守 UNKNOWN**；真实完成证据先 PG 提交再 Redis SETTLE；在途已续租长调用可能中断/UNKNOWN，不承诺跨故障续租；用户无需运维即可重试/继续新对话/询问失败原因（失败事实持久化在 PG）/发起新任务；不丢事实、不超发、不乱序。
- **升级口径**：当前生产使用人数极少。发布前向用户发维护通告；维护窗口内排空旧在途 Run/Task/模型调用并备份，直接升级（含生产 0067→0069 与合并后的 0070 迁移）；升级完成后用户通过 `/new` 开启新会话即可使用；已完成历史会话/消息/审计/产物仍需可查、可重放、按既有权限访问。不做 PG↔Redis 双写/双读兼容层，回滚走上一版本镜像+数据库备份（§4.2/§4.4）。
- **内部存储语义变化仅限内部**：`RuntimeSnapshot` 改为租户内共享内容行后，Run/历史/重放接口返回的冻结内容等价；`snapshot.run_id` 不再作为归属依据，改按 `(tenant_id, snapshot_id)` 校验；调用方可见的会话/历史/审计查询结果不变。
- **代码质量**：按项目规范所有改动有测试（含真实 PG 15.5 / Redis 6.2.20 集成与故障/迁移测试）、函数 ≤50 行、无松散类型、显式错误处理、无静默吞错、租户维度存在性检查按租户计数、无未参数化 SQL/硬编码凭据、无 tight-loop 网络调用；详见 NFR-COMPAT-01/NFR-QUAL-01。

### 2.5 验收条件

#### 2.5.1 业务规则与约束

| ID | 类型 | 描述 | 验证场景 |
|---|---|---|---|
| DR-001 | 容量不变量 | 任意时刻 KEY/QUOTA_GROUP 的 `inflight`、滚动窗口请求/token 不得超过当前配置上限；超限显式拒绝并按 workload 记指标 | S-02/S-05/B-02/E-01 |
| DR-002 | 状态机、PG 终态前置校验与单调完成 | 租约 `ACTIVE→SETTLED`、`ACTIVE→UNKNOWN`、`UNKNOWN→SETTLED`；PG evidence 终态在提交前校验 tenant/attempt/owner/actor/epoch/状态/证据合法性（条件 UPDATE+RETURNING；同结果幂等回放，矛盾结果拒绝且不改 PG；SUCCEEDED/FAILED 要完成证据；NOT_SENT 仅 state=ACTIVE+可信未派发证据，PG/Redis UNKNOWN 不得被陈旧 ACTIVE 覆盖；UNKNOWN→SETTLED 单调不可逆）；外部 API 拒 UNKNOWN+NOT_SENT，仅受信内部证据对账可按 PG 终态证据结算 | S-03/S-04/E-01/E-07/E-09/E-10/B-01 |
| DR-003 | 幂等与归属 | 同 `call_attempt_id` 重复预占同身份复用原租约，不重复计数；身份不一致 `MODEL_CALL_LEASE_LOST`；Task/Probe/Run 归属与 actor 不能被请求篡改 | S-02/S-05/E-02 |
| DR-004 | 失败可见 | Redis 不可用、OOM/READONLY/CLUSTERDOWN/超时、控制态缺失/`run_id` 变化触发 `AUTO_RECOVERING` 自动重建、解析/凭据失败、结算/证据失败均产生可重试错误/指标/日志，不静默放行或超发；恢复后用户无需运维 | S-04/E-01/E-04/B-05 |
| DR-005 | 事实权威 | canonical 事件、Run/Task 状态、快照、审计、投递仍由 PG 持久化；Redis 丢失只影响实时控制可达性，历史/审计仍可追溯 | S-06/E-04 |
| DR-006 | 配置实时性、锁与排空范围 | 配置读取/预占持 `FOR SHARE` 到 Redis reserve+证据提交；Console 所有影响 reserve 的配置变更按固定顺序 `FOR UPDATE` 同组行串行；**排空仅在既有 `requires_drain` 规则成立时要求无 live/UNKNOWN**（降并发/收紧 RPM/TPM/换额度归属/换 provider/endpoint）；扩容、同目标密钥轮换、紧急停用按既有语义实时生效，不被在途阻塞；关闭排空竞态且不扩大正常业务范围 | S-05/E-01/E-11/B-06 |
| DR-007 | 事件顺序与事务归属/崩溃 | 事件组单事务连续 seq、提交后可见；副作用前先提交意图/前置事件（仅已有 ToolOperation 的异步工具维护既有 intent，同步工具不新增）；完成边界结果/审计/事件按调用方事务原子提交；模型完成证据+模型审计先 PG 提交再 Redis SETTLE；失败整组回滚、唤醒失败慢补查、delta/SSE 不延迟；副作用后崩溃按既有恢复语义不盲目重放 | S-01/E-02/E-04/E-10/B-06 |
| DR-008 | 草稿测试长事务与完整期限 | Draft Shell 用 Console 权威 `control.skill_draft` 专用占用字段+同行锁短事务；acquire/release/delete/archive 无跨 Shell PG 事务/连接；占用覆盖获取归档/解包/workspace 准备/命令/差异扫描/回写/释放的绝对操作期限，启动前检查剩余时间、超时停止，无高频 PG 续租；崩溃/过期按 PG 时钟回收；revision CAS 与删除竞争正确；不用 Redis draft lease | S-08/E-03/B-06 |
| DR-009 | 回滚可操作 | 发布前有镜像/数据库备份；排空后迁移可预检、可执行、可回滚到上一版本镜像+备份；无旧表双写/双读 | S-06/B-04 |
| DR-011 | 快照共享与引用保护 | 同租户 `(tenant_id, content_hash)` 共享不可变完整内容；full-column hash 不替代内容，冲突/不一致中止；读路径按 tenant+snapshot_id 仅取所需列；引用创建持快照行 `FOR KEY SHARE` 至引用提交；清理 `FOR UPDATE` 后三类引用（含软删行保守计入）`NOT EXISTS` 才**物理删除**；不删仍被 Run/Continuation/MemoryJob 引用的行 | S-09/B-04/B-06 |
| DR-010 | 渠道中立回归 | 共享 Run/事件/取消/任务/消息投递调度优化不得改变 IM 通道适配、入站身份/去重、流式回复/终态投递协议、企微/WebChat 行为；**企微与 WebChat 必覆盖**（分别覆盖 Connector/出站确认与 Web 流式/历史/主动推送分流），并跑渠道中立机检；MSSWWeb 等外部 IM 入口共用渠道中立路径且无专属改动，不单独做人工回归（仅实现触及专属桥接时补定向 smoke） | S-10/E-04/S-07 |
| DR-012 | 用户可见不变与升级边界 | 纯代码改造维度正常路径最终用户功能/API 语义/错误码保持不变；故障行为按 NFR-REL-01 单独定义（fail-closed/显式失败，不承诺故障期不间断服务）；升级前维护通告并排空旧在途，升级后切换新会话可用，已完成历史/消息/审计/产物保持可查；不双写/双读 | 场景 S-01/S-06/S-10/B-05/B-06；契约/功能回归测试 |
| DR-013 | 精简证据、READ COMMITTED 恢复栅栏与续租语义 | reserve 返回 allocation/发上游前提交精简证据（含 Task actor/初始 lease_until/deadline；不存 dispatch 历史/实时计数/续租历史）；renew 零 PG IO；控制态丢失后 leader 用 READ COMMITTED 配置行 `FOR UPDATE` 等待在途 reserve 事务结束，再以**新 SQL 语句**（非 REPEATABLE READ/非同语句 CTE）读两个 PG 集合（open ACTIVE/UNKNOWN；SETTLED AND retention_until>now UNION ALL），逻辑分窗口/重放；仅初始 lease_until 有效恢复 ACTIVE，过期保守 UNKNOWN；dispatch 重置；无 TTL 清空/无需运维 reset | S-03/S-04/E-05/E-06/E-08/E-09/B-01 |
| DR-014 | Lua 显式 KEYS、routing 与 attempt 期限 | 所有 Lua key 显式 KEYS 同 slot；reservation 映射存最小 routing identity 供 API renew/settle 一次读取定位（≤2 Redis RTT），内部 context 1 次 Lua；SETTLED 保留 max(settled_at+最小保留期, deadline+结算宽限)，窗口内幂等，清理后显式 LEASE_LOST；不得更晚 deadline 延长/超原 deadline 再预占；UNKNOWN 管理结算 Console 鉴权+先授权审计+受信调用+action_id 绑定目标/actor/内容+PG 结果审计 | S-03/E-01/E-08/E-12/B-01/B-06 |
| DR-015 | 完成证据/审计、Redis 释放与 UNKNOWN 对账 | 真实结果先 PG 条件更新 evidence 终态+模型审计/完成事实并提交，再 Redis SETTLE 按已提交 outcome/usage 幂等；PG 失败保守保留；Redis SETTLE 失败由 caller 重试，崩溃由 SWEEP 对过期 ACTIVE 与 unknown:index 轮转 UNKNOWN 合并批次按 PG 终态证据对账释放（无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、未完成 UNKNOWN 不重复 UPDATE、不按年龄释放、evidence 清理不得先于核对且 Redis 仍占用/不可用跳过）；AuditBatcher session 归属，主事务持锁不调用；同步工具不新增 ToolOperation | S-01/E-01/E-07/E-10/B-06 |
| DR-016 | 管理结算顺序与幂等绑定 | Console 授权审计 COMMIT（确定性 PK，绑定 tenant/actor/attempt/操作/证据摘要/override 原因，同 action_id 内容不一致拒绝）→Runtime PG evidence 终态条件更新 COMMIT→Redis SETTLE→Console 结果审计（确定性 PK 可补写）；授权审计失败不释放；不重复释放/不永久丢授权 | S-05/E-12/B-01 |
| DR-017 | 缺失 PG 证据的过期预占恢复 | RESERVE 成功但 PG evidence 未提交/回滚且 Redis 健康不触发重建时：SWEEP 查到过期 ACTIVE 无证据不直接释放；触发现有租户恢复流程，经 READ COMMITTED 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 事务结束后重查；仍无证据（未提交证据绝不允许返回 allocation/发上游）则在重建中排除该预占并释放容量；PG 查询失败/事务尚未结束/证据存在（含 UNKNOWN）不直接释放；不新增表/索引/后台任务/正常路径 IO | S-03/S-04/E-05/B-06 |

#### 2.5.2 功能验收场景

> 场景唯一源：`runtime-pg-io-reduction.scenarios.md`。下表只列映射与设计影响。

| 场景ID | 设计影响 / 备注 |
|---|---|
| S-01 | 对话 Skill 长循环：事件成组、Redis 模型控制、SSE 实时、取消、审计完整；同基线脚本对比 PG/Redis 操作量 |
| S-02 | 定时任务 50 模型 + 50 工具执行：Task 容量预占/续租/结算、事件/checkpoint、重试与结果投递 |
| S-03/S-04 | Redis 故障/恢复：READ COMMITTED 栅栏+新语句两 PG 读取集合（UNION ALL）、仅初始租约有效恢复 ACTIVE、过期 UNKNOWN、dispatch 重置、完成证据 PG 前置校验/合法释放、SWEEP 覆盖 ACTIVE+UNKNOWN 对账、无 TTL 清空/无人工 reset、用户重试/新对话/新任务 |
| S-04 | Redis 不可用/控制态缺失/证据自动重建：fail-closed、无人工 reset 自动恢复、用户继续对话/新任务、审计/历史保留 |
| S-05 | Console 降额/轮换/停用与排空检查：实时配置、活跃/UNKNOWN 占用、Redis 故障 fail-closed |
| S-06 | 直接升级与回滚：排空、备份、迁移、历史可查、回滚镜像+备份 |
| S-07 | 多副本 Runtime/Worker 并发事件/SSE/取消/leader 故障切换与空闲低扫描 |
| S-08 | 长 draft shell、并发草稿测试、Console 权威 PG 短事务占用、workspace 2 事务与配额/清理；无跨 Shell 事务/连接、无 Redis draft lease、过期/崩溃回收、delete/archive 同锁 busy |
| S-09 | `RuntimeSnapshot` 共享（生产 1,649 行/112 hash、93.2% 重复）、按需列读、引用保护清理不误删共享行、迁移逐列预检 |
| S-10 | 渠道回归：**企微 + WebChat 必覆盖**，验证消息、流式回复、断线/取消、后台任务与消息投递行为不变 + 渠道中立机检；MSSWWeb 等外部 IM 入口因共享层中立且未改专属桥接不单独人工回归 |
| E-01 | Redis 超时/丢响应/切主/控制态丢失/证据写失败/绑定冲突：显式 fail-closed、PG 终态前置校验、非法/矛盾结算不污染 PG、显式 KEYS/routing 预算、attempt 原期限 |
| E-02 | Worker 租约丢失、Task 事件/checkpoint 崩溃恢复与审计不丢 |
| E-03 | Workspace 目录准备失败/命令崩溃/usage 刷新失败与 Console PG 占用补偿 |
| E-04 | 事件/TaskEvent 边界提交失败、副作用前后崩溃、AuditBatcher session 归属/坏行隔离/稳定 ID、矛盾/确认丢失重放、唤醒/SSE 补查 |
| E-05 | READ COMMITTED 恢复栅栏与缺失 PG 证据预占恢复：RESERVE 成功、PG evidence 未提交时重建；配置 FOR UPDATE 阻塞在途 reserve，随后新 SQL 查询可见此前提交证据；Redis 健康但 PG 回滚/崩溃（SWEEP 触发既有恢复流程，栅栏重查仍无证据排除预占/释放容量）与 PG 延迟提交（栅栏等待事务结束保留有效占用）两分支；交付/不超发/不泄漏 |
| E-06 | 续租后初始 PG 租约过期重建：保守 UNKNOWN 不释放容量，原调用迟到完成/持久结算后可幂等释放，不错误恢复 ACTIVE |
| E-07 | PG 终态已提交、Redis 未 SETTLE 时崩溃：初始状态覆盖 ACTIVE/UNKNOWN/重建后 UNKNOWN，SWEEP 按 PG 终态对账释放（轮转批/无过期 ACTIVE 且无待核对 UNKNOWN 时零查询/不重复 UPDATE/不按年龄释放/evidence 清理不早于核对） |
| E-08 | 恢复两个 PG 读取集合（open + SETTLED retention_until>now UNION ALL）：窗口/重放分类、NOT_SENT 不计窗口、合法重放、原 deadline 不可延长/超期拒绝 |
| E-09 | Task 租约重建 actor/owner/tenant/epoch 权限一致；非法 actor/租户/owner/epoch 请求被拒且 PG evidence 不变；Task 软删/终态 reserve 拒绝/存量收口释放 |
| E-10 | 完成证据/审计/事件事务中断、矛盾结果重放、提交确认丢失：已持久结果不被覆盖、不重复审计、同步工具不新增 ToolOperation、无补偿链 |
| E-11 | 有在途调用时扩容、同目标轮换、降额、换归属/provider/endpoint、紧急停用：保持既有 requires_drain 差异化规则与实时生效语义 |
| E-12 | 管理结算顺序（授权审计→PG 证据终态→Redis SETTLE→结果审计）与异常退出；同 action_id 不同 attempt/actor/授权内容拒绝；授权不丢、结果可补写、不重复释放 |
| B-01 | UNKNOWN 上限、两 PG 读取集合/逻辑三分类自动重建、settled:index/原 deadline、SWEEP 覆盖 UNKNOWN 轮转对账、API-30 先授权/绑定 action_id、显式 KEYS/routing、控制 key/evidence 清理边界、保留量硬上限/持续到期吞吐/清理中断幂等/大量 tombstone 有界恢复/清理负载在线影响 |
| B-02 | 性能强制门禁（修订原则）：同环境重复 A/B，单位成功请求 PG 总 IO 降、吞吐/成功率/关键延迟无重复退化、原始数据/分项完整、近零/噪声解释、正常 IO 预算（195 次理想 SQL 2,535→780 仅估算）、完整脚本/最热 master/证据 WAL/索引/HOT/稳态内存 |
| B-03 | 空闲循环扫描、partial index 命中、长事务年龄与连接 pre_ping 回归 |
| B-04 | 迁移前存在 UNKNOWN/旧审计/历史 Run 的备份与升级边界 |
| B-05 | 正常路径最终用户功能不变回归 + 维护通告→排空→`/new` 新会话→历史/消息/审计/产物可查 + Redis 控制态丢失后用户无需运维继续对话/询问失败原因/新任务 |
| B-06 | 第三轮收敛验收：READ COMMITTED 恢复栅栏/新 SQL 可见性、两 PG 读取集合 UNION ALL、UNKNOWN 轮转对账/证据清理顺序、PG 终态前置校验/NOT_SENT 保护/矛盾结果、管理结算顺序/action 绑定、正常 IO 预算证据 |

#### 2.5.3 非功能指标

| 指标ID | 目标 | 测量方法 |
|---|---|---|
| NFR-PERF-01 | **强制完成门禁（修订验收原则）**：同硬件/数据量/profile/副本/版本重复 A/B；单位成功请求 PG 总 IO 必须明显下降，主要场景吞吐/成功率/关键延迟不得出现可重复退化；原始数据/分项完整呈现，近零/噪声项单独解释，必要 evidence/锁分项局部上升计入总成本不机械判失败，低/高并发预算分别解释，Redis 故障与正常性能分开评价，不得靠少审计/事件/功能/并发掩盖。正常 IO 预算：配置+evidence 1 PG 短事务/1 Redis Lua；renew 0 PG/1 Lua；完成 1 PG 短事务/1 Lua；API-17/29 续租 0 PG/≤2 Redis 往返、结算 1 必要完成事务/≤2 RTT；空闲无过期/待对账不查 evidence 业务行；195 次调用相关 SQL 理想估算 2,535→780（约 -69.2%，仅估算，实际必须复测）；覆盖全场景与 Redis 完整脚本 P50/P95/P99、最热 master、UNKNOWN/SETTLED/reservation/evidence 稳态内存 | 同 profile 优化前后同环境重复基线；生产 PG15.5 无 stats 扩展用可用视图/慢日志，本地/staging 加 explain；Runtime `/metrics`+Redis INFO；性能报告为 Task 完成必需证据 |
| NFR-REL-01 | 生产 Redis 4M2R/volatile-lfu/无 AOF/无全局 WAIT：故障时新 reserve fail-closed 可重试；**READ COMMITTED 恢复栅栏**：leader 先配置行 `FOR UPDATE` 等待在途 reserve 短事务结束，再用新 SQL 语句读取两个 PG 集合（open ACTIVE/UNKNOWN + SETTLED retention_until>now UNION ALL），不用 REPEATABLE READ/同语句 CTE，逻辑分窗口/重放；仅初始 lease_until 有效恢复 ACTIVE，过期保守 UNKNOWN（不承诺已续租跨故障继续），dispatch 重置；**完成顺序/合法性**：PG evidence 终态提交前校验 tenant/attempt/actor/owner/epoch/状态/证据合法与矛盾冲突（条件 UPDATE/RETURNING），COMMIT 后才 Redis SETTLE 按已提交 outcome/usage；Redis SETTLE 失败由 caller/SWEEP 对账释放（覆盖 ACTIVE 与 UNKNOWN/重建后 UNKNOWN，轮转批、无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、未完成不重复 UPDATE、不按年龄释放、evidence 清理不早于必要核对；过期 ACTIVE 在 PG evidence 缺失时触发既有租户恢复流程，栅栏后仍缺失则按未提交绝不允许派发排除预占/释放容量，PG 查询失败/事务未结束/真实 UNKNOWN 不直接释放）；不 TTL 清空/无人工 reset/不超发/不重复结算/不丢乱事实；用户无需运维即可重试/新对话/新任务；PG 保留执行权/准入/canonical/审计/证据权威 | 真实 PG/Redis 故障注入（含在途 reserve 阻塞+READ COMMITTED 可见性、续租后初始租约过期、ACTIVE/UNKNOWN 下完成证据与 Redis 未释放崩溃、replay 期 SETTLED、Task actor、非法/矛盾结算 PG 不变、管理结算崩溃）+ 审计/事件/用户重试断言 |
| NFR-ARCH-01 | Redis 只承载高频调度/提示/可重建控制态；配置/凭据/审计/事件/业务事实只在 PG；key 同 slot 契约集中；禁双写/兼容读取 | 架构机检 + Redis key 扫描（无密钥/正文）+ slot 计算 + 测试 |
| NFR-CAP-01 | 生产 Redis 6.2.20（4 master，各 2C/4G/2.79GB maxmemory，used≤135MB）余量充足；键体积有界、活跃/tombstone 无被动 TTL、UNKNOWN 有上限；完整脚本 P50/P95/P99 含 `INFO server` 与同租户最热 master 400/600/800 可接受；稳态内存按 SETTLED≈完成率×保留时间、evidence 行≈ACTIVE+UNKNOWN+保留期 SETTLED 估算；v0.8 起按 **500 执行槽位**评估，sweep 有界多批主动清理覆盖正常完成速率（见 §3.5），RESERVE 保留量硬上限（`model_control_max_retained_attempts`）截断快速失败风暴/扩容超限，保证单租户控制面内存有界、不超单 master maxmemory；容量设计拓扑以最新只读探针 `build/REDIS-ENVIRONMENT.md` 为准：4 master + 2 replica（6 节点 2C/4G/50GB NVMe；每 master `maxmemory=2,791,000,000` ≈2.6GiB，`volatile-lfu`、无 AOF）；保留量上限候选 500,000 仅作初始值，须经真实数据/持续流量/恢复校准，且只提供单租户 attempt 数硬上限（单 master 总内存还取决于实测预算与共享负载） | 基线脚本+Redis INFO+生命周期/上限/恢复/UNKNOWN 对账测试+同租户压测与完整脚本 A/B + 保留量上限/背压/清理吞吐/恢复规模/持续流量校准测试 |

| NFR-COMPAT-01 | 纯代码改造维度正常路径最终用户可见功能与 API 语义/错误码不变；**配置扩容/同目标密钥轮换/紧急停用按既有 `requires_drain` 语义实时生效，不因行锁/排空逻辑扩大阻塞**；内部优化不改变用户结果；Redis 控制态恢复后用户无需运维即可重试/继续对话/询问失败原因/新任务（在途已续租长调用可能中断/UNKNOWN，不承诺跨故障续期）；坏行隔离/批失败显式；Draft 互斥/删除正常 | 既有契约回归 + 真实浏览器 S-01/S-10/B-05/B-06 + 坏行/恢复/排空规则测试 E-11 |
| NFR-QUAL-01 | 代码质量：所有改动有 unit/integration 测试；函数 ≤50 行/单职责；无松散类型、无静默异常、显式错误；租户存在性检查按租户 count；无硬编码凭据/未参数化 SQL/tight-loop 网络调用；放弃兼容层/过渡适配器 | CI pytest/ruff + code review + 迁移/故障/并发测试 + B-06 |
#### 2.5.4 验证环境假设

| 维度 | 假设 | 验证方式 / 参数 | 不满足时 |
|---|---|---|---|
| 容量 | 单 Run 隔离栈（194 主循环模型 + 1 非工具调用 + 193 工具；0ms 探针）；Task 50 模型 + 50 工具；容量 profile 400/600/800；生产目标拓扑见 PRD | `baseline/run_profile_baseline.py` 同脚本 A/B；既有 `tests/acceptance/capacity` profile；真实 Redis Cluster/故障代理按测试环境提供者 | 记录缺失环境/owner，拆分本地操作量与 staging 复测，不当成生产通过 |
| 硬件 | 生产实测：PG 15.5 主库+streaming/quorum standby（8C/16G/500GB NVMe）；Redis 6.2.20 Cluster **4M2R**（节点 2C/4G，`maxmemory≈2.79GB`，208/211 无 replica，`volatile-lfu`，无 AOF）；本地/CI 隔离栈 Redis 已统一为 `redis:6.2.20`（本地 baseline 7.4 数据仅历史参考，需按 6.2.20 复测） | 人工核对节点规格；生产探针 `scripts/probe_runtime_redis_control.py`/`probe_runtime_pg.py`；本地 `iostat`/cgroup 只作参考 | 缺少目标硬件或生产拓扑变化时记录环境差异/owner，不用本地数字替代生产容量结论 |
| 依赖 | 真实 PostgreSQL（PG 15.5；生产无 `pg_stat_statements`/`pg_stat_io`，`track_io_timing=off`；CI 已对齐 `postgres:15.5`，本地开发 PG 15.18）、真实 Redis 6.2.20（standalone + Cluster；本地/CI 统一 6.2.20）；无需生产库/生产外部平台；生产迁移前为 0067，需先覆盖 0068/0069 | 验收栈隔离库 + FaultProxy/真实测试 Redis 6.2.20；集群 slot/Lua `TIME`/`INFO server`/同 slot 脚本集成；`run_id` 变化与自动重建故障注入 | 缺真实 Redis Cluster 时以契约 slot 测试 + 本地 standalone 集成先跑，生产切主/无副本节点验收列外部阻塞项并记录 owner |
| 测试预算 | Task tests 真实集成覆盖模型控制状态机/事件/workspace/迁移；人工场景覆盖 Redis 集群/故障、容量 400/600/800 和发布回滚 | `make acceptance`（自动空库+Redis 号位）、定向集成、人工 scenarios | 未覆盖项显式记录风险与 owner |

## 3. 技术设计

### 3.1 现状与边界

| 维度 | 内容（带证据） |
|---|---|
| 受影响入口与调用链 | 对话 Run：`POST /v1/runs` → `run_service._create_run` → `executor` → `PooledModelProvider._select_and_reserve` → `ModelAllocator.allocate` → `ModelCapacityService.reserve/renew/settle` → `model_capacity_store/model_dispatch_store` → PG `model_*` 表；事件：`RunService._persist_event` → `EventBatcher` → `canonical_event/conversation`；checkpoint：`application/execution_checkpoint.py`/`run_service` → `RunContinuation`；审计：`runtime/audit_writer.py`；draft/workspace：`draft_test_workspace.guard`/`workspace_store`/`workspace_shell`；后台：`main.py:_start_loops`、`ContinuationPump`、`MemorySupervisor`、`MessageDeliveryPump`、`channel_retention`；Task：Worker `agentic/model.py:CapacityModelPool` → `TaskCapacityClient` → Runtime API-29 `api/model_capacity.py:TaskCapacityPort` → 同容量服务；Task 事件/checkpoint：`agent_worker/application/agentic/events.py`、`checkpoints.py`；Console 排空：`model_credential_repository.has_live_leases`、`model_quota_group_repository.has_live_leases`。 |
| 受影响调用方、契约与测试 | 内部 API-17 `/internal/model-capacity/reservations/{id}/renew|settle`、API-29 `/internal/model-capacity/task-reservations` 仍被 Console 探针与 Worker 调用；`muad_contracts.model_pool` DTO 与错误码；`tests/agent_runtime/test_capacity_webchat_*`、`tests/agent_worker/test_scheduled_v2_task_capacity.py`、`tests/acceptance/capacity/test_model_execution.py`、`test_capacity_webchat_*`；事件/追尾/草稿/工作区/保留清理相关验收测试；迁移测试 `tests/migrations/test_*`。删表和改语义会要求同版本更新测试/Spec，不能保留旧 PG 逻辑。 |
| 可复用的既有机制与惯例 | `packages/contracts` 的 hash-tag key 构造（`im.py`/`auth_cache.py`）；`muad_common.redis_client.create_redis_client/create_pubsub_client`（单机/集群统一入口）；平台 SDK `session/redis_manager.py` 已使用 Lua `EVAL/EVALSHA`（证明权限，但模型脚本仍需独立同 slot key 契约）；`EventBatcher` 已有批量写 `canonical_event` 与源锁序；`audit_writer` 已有脱敏；`WorkspaceStore` 已有 metadata/usage 分离；`contracts.platform_settings` 的 `ModelPoolSettings/CapacitySettings` 冻结策略；`run_service._snapshot_hash` 已有 `content_hash` 计算基础；`Executor` 已有 lease epoch/owner fence 语义。 |
| 明确不改的部分 | PG 仍是 Run/Task 执行权、准入计数、canonical 事件、快照内容、会话/投递、memory、artifact 和所有审计的唯一事实源；取消/终态/错误码用户可见词汇保持；模型配置/凭据格式、Console UI、模型协议、渠道/交付链路不变；IM 网关/Connector/im-core 的通道适配、入站去重、通道消息/出站确认协议、企微流式回复与投递状态机完全不进入改动范围（只共享 Runtime/Worker 的 Run 执行、canonical 事件、`message_delivery` 泵调度与 task 路径，需回归）；不做 PgBouncer/缩池、不做 Redis Stream 替代事件。 |
| 约束与未知项 | 约束：`model/harness-model`、`time/harness-time#RULE-002`、`arch/harness-arch`、`persistence/harness-data`、`snapshot/harness-snapshot`、`worker/harness-worker`、`secret/harness-secret`、`test/harness-test#RULE-test-001`（矩阵见文末）；生产实测已确认：Redis 6.2.20 Cluster **4M2R**（208/211 无 replica）、`volatile-lfu`、无 AOF、`min-replicas-to-write=0` 且**配置/拓扑不可改**，PG 15.5（主库+streaming/quorum standby）、**无 `pg_stat_statements`/`pg_stat_io`**、`track_io_timing=off`、生产迁移版本 0067（仓库 head 0070）；`RuntimeSnapshot` 生产 1,649 行中仅 112 个 `content_hash`（93.2% 重复，平均约 24KB/行）；治理风险：208/211 无副本故障不可用边界、无 AOF 重启/切主靠 `run_id` + PG 证据自动重建、维护窗口/RPO 由运维确认；生产 SQL 级耗时归因需依赖本地/staging（`pg_stat_statements`）与生产表/索引/WAL 计数，详见 `build/REDIS-ENVIRONMENT.md`、`build/PG-ENVIRONMENT.md`。 |

### 3.2 方案选型

#### 备选方案对比

| 对比维度 | 权重 | 方案A：Redis Lua 控制面 + PG 去放大 + 直接升级 | 方案B：仅 PG 索引/池/调参 | 方案C：Redis 缓存 + PG 双写兼容层 |
|---|---:|---|---|---|
| 功能完备性 | 30% | 5 / 5：控制面/容量/租约/排空全部覆盖，事实边界清晰 | 2 / 5：保留热行写/长事务/逐事件放大，无法满足 FEAT-01/03/05 | 4 / 5：看似兼容但双写一致性/未知边界复杂，违背无兼容要求 |
| 性能预期 | 25% | 5 / 5：模型控制 PG 写锁归零，事件/workspace/审计大幅减事务 | 2 / 5：历史 A/B 与代码 review 已证明瓶颈在写放大/热行 | 3 / 5：多一次写/读放大，性能回退 |
| 实现复杂度 | 20% | 3 / 5：Lua 状态机、集群 slot/迁移成本中高 | 5 / 5：改动小但无法达标 | 2 / 5：双写修复/兼容层/清理逻辑最复杂 |
| 维护成本 | 15% | 4 / 5：控制面集中 contracts+少量 Lua，旧逻辑删除 | 4 / 5：旧代码保留但持续 IO/锁问题 | 1 / 5：长期两套真相、双故障模式 |
| 风险评估 | 10% | 3 / 5：需明确 Redis fail-closed/证据自动重建与无副本边界 | 3 / 5：风险是问题持续恶化 | 1 / 5：数据不一致/难以回滚 |
| **最终得分** | **100%** | **4.10** | **2.85** | **2.60** |

#### 关键决策记录

| 决策点 | 选择 | 被否决项 | 理由 | 可逆性 |
|---|---|---|---|---|
| 模型控制面所有权 | Redis 只存 live 控制态/索引，PG 保留配置、审计与最小调用执行证据；同租户 `{tenant_id}` hash tag | 全部留在 PG；Redis 做 PG 缓存 | PRD FEAT-01/05；消除热行事务；Redis 不是事实源，不需要兼容回源 | 中：回滚需恢复旧镜像+数据库备份（无 PG↔Redis 双写） |
| 配置读取 | 每次 **reserve** 在 Runtime/受信入口读当前 PG 配置（短事务配置行 `FOR SHARE`，持至 Redis reserve+证据提交；成员/凭据启用、额度上限、当前 revision/key 身份）；Console 所有影响 reserve 的配置变更 `FOR UPDATE` 同组行串行，**排空仅按既有 `requires_drain` 规则**（扩容/同目标轮换/紧急停用不阻塞在途）；renew 只读 Redis，settle 先补 PG 证据后 Redis | Redis 存长期配置副本；TTL 缓存配置；所有变更一律排空；无锁读配置后释放再做 Redis reserve | 保证实时生效与无排空竞态，同时不改变既有正常业务规则；消除旧三张控制表热行写 | 易：配置读查询/行锁可收敛；保留现有 requires_drain 语义 |
| Task/Worker 容量入口 | 保留 Runtime API-17/29 受信 HTTP；reserve 在配置 `FOR SHARE` 短事务内复核 Task owner/actor/当前目标并写 Redis lease+精简证据（含 Task actor/execution/owner）；renew 只核 Redis 冻结 actor/owner/epoch，不读 PG（Task 软删/终态后 renew/settle 仍用于存量释放，reserve 拒绝软删/终态/actor 不符，E-09）；settle 先 PG 补证据终态/审计后 Redis；API-17/29 renew/settle 通过 reservation 映射 <=2 Redis RTT，内部上下文 1 次 Lua | Worker 直连 Redis 共享协议；走 Console 解析；renew/settle 重新查 TaskExecution actor | 保持 Runtime 容量控制边界与授权事实；降 PG IO 且保证重建后 actor 权限一致 | 中：API-29 线协议保持，内部实现切换 |
| 事件批次 | `EventBatcher.submit_group` 原子组 + 仅对已就绪并发请求微批（跨 Run 合并、串行组不自等、低并发/无其他就绪直接 flush、flush_now 不入窗口）；按副作用边界 flush，副作用前意图/前置事件先提交；完成边界结果/审计/事件按调用方事务原子提交；**仅已有 ToolOperation 的异步工具维护既有 intent，同步工具不新增 ToolOperation**；delta/SSE 不延迟；失败整组回滚/唤醒慢补查；崩溃后既有恢复语义 | 保持逐事件 submit；固定等待低并发；未提交事件延迟到副作用后；给同步工具形式统一新增 ToolOperation | 串行生产者自等消除、保留吞吐收益；不改变同步工具体系与现有锁序 | 易：组接口内部可回退单条（测试基准） |
| 运行/任务租约 | **不新建窄租约表**；保留 `run_record`/`task_execution` 现有租约字段与锁序，把 `ix_run_record_running_lease_until(lease_until) WHERE status='RUNNING'`、`ix_task_execution_running_lease_until(lease_until) WHERE status='RUNNING'` 替换为不含 `lease_until` 的运行态部分索引（`(id) WHERE status='RUNNING'`），并为两张表设置 `fillfactor=80`；`TaskExecution.last_checkpoint_id` 停止更新并删除列，恢复/等待改读 `(execution_id, checkpoint_no DESC)` 最新 checkpoint | 新建 `run_lease`/`task_execution_lease` 窄表；保留 `lease_until` 部分索引；仅去索引 | 心跳只更新 `lease_until/heartbeat_at/update_time`，这些列不在新索引中即可 HOT；避免拆分执行权事实源、改造锁序与 25+ 处读取；`last_checkpoint_id` 是每次 checkpoint 的额外宽行 UPDATE，单独删除 | 易：索引/reloptions/列变更可随直接升级迁移；EXPLAIN 与 `n_tup_hot_upd` 验证 |
| 快照共享 | 租户内 `(tenant_id, content_hash)` 唯一不可变完整内容；full-column hash；冲突逐列校验；读路径 `(tenant_id, snapshot_id)` 仅取所需列；引用创建持 `FOR KEY SHARE` 至引用提交；清理 `FOR UPDATE` + 三类引用（含软删行保守计入）`NOT EXISTS` 后物理删除；竞争失败方按 hash 重试/重建 | 每 Run 复制 JSONB；只存 hash；仅无锁 NOT EXISTS；软删保留残行 | 生产 93.2% 重复支持共享；行锁协议关闭引用竞争；物理删除避免残留 | 中：删除 run_id/唯一约束并改读路径；迁移逐列预检/引用/备份 |
| Draft guard | Console 权威 PG 短事务专用占用字段（`test_lease_owner_token/test_execution_id/test_run_id/test_lease_until`）+同草稿行锁；占用期限覆盖获取归档/解包/workspace 准备/命令/差异扫描/回写/释放的**绝对操作期限**，启动前检查剩余时间、超时停止执行，无高频 PG 续租；acquire 与返回归档同事务，release compare-token；delete/archive 同锁 busy/过期按 PG 时钟回收 | 现状跨 Shell advisory 事务；Redis draft lease/TTL；只按 shell timeout+裕量导致准备/回写阶段过期 | 消除长事务/连接占用，与 Console 删除共享 PG 权威，覆盖完整生命周期且无 Redis 依赖 | 易：占用字段/短事务可迁移；保留 revision CAS |
| Workspace 生命周期 | acquire+quota 合并 1 短事务；命令后 usage 更新+release 合并 1 短事务 | 当前 5 个短事务；只用缓存 usage | 不改变 PG 权威，直接把每工具 5→2 事务；配额检查仍实时 | 易：metadata 接口可逐步收敛 |
| 后台循环 | 维护/清理/回收 leader-only（Redis lease）；实时泵/领取/追尾/取消用事件唤醒 + 慢兜底；取消按进程批量查 PG | 所有 Pod 1s/2s/5s 重复轮询 | 消除 8 Runtime/4 Worker 副本空转；PG 领取/租约仍是权威 | 易：按 loop 关闭 leader/wake 退回原轮询 |
| Run 并发/执行权 | Run/Task claim、lease、epoch、fence 仍在 PG；Redis 只做模型调用实时控制与提示 | 把 Run/Task 租约搬 Redis | PRD 边界、`RULE-time-002`、`RULE-arch-001`；执行权是耐久事实 | 易：明确不改 |
| 遗漏项优化（审计/终态/事件组/产物/读路径） | **AuditBatcher session-aware**：工具回合批插工具结果事务；有完成事务的 model 审计用该事务；独立/Probe 无事件事务审计按表微批已就绪请求；EgressAudit 按请求前后独立批处理；模型完成证据+模型审计同事务先 PG 提交再 Redis SETTLE；entry 入队前稳定 ID/重试复用，低并发直接 flush、有界背压、坏行隔离、关闭 drain、无 Redis 队列/双写/补偿，移除未接线 EgressAuditSpool；终态 SQL 合并、产物单事务+唯一表达式索引、memory_cache 实时、checkpoint/时钟折叠、`_tail_stop`/取消/通知批查、审计表监控不盲删 | 每条审计强制独立事务；主事务持锁等 AuditBatcher；事件完成边界与审计事务拆成不可协调两套；通用 GenericBatchWriter | 批收益与事务原子性按场景归属；不新增持久机制/补偿链；同步工具不扩写 | 易：批入口/单条入口保留测试基准，不双写 |
| 用户可见与升级口径 | 纯代码维度正常路径用户功能/API 语义/错误码不变；配置变更遵守既有 `requires_drain`（扩容/同目标轮换/停用实时生效不阻塞在途）；故障自动恢复无需运维，在途已续租长调用不保证续期，用户可重试/新对话/新任务；升级通告→排空→`/new` 新会话；历史可查；不双写/双读/兼容层 | 在线无损迁移/双写；承诺故障期零失败或所有在途必续期；扩大排空范围；改变用户结果 | 生产低流量、故障单独定义、正常路径语义不变；优化只作用于内部 | 中：回滚走镜像+备份 |
| Redis 故障/丢状态 | 生产 Redis 配置不可改（4M2R、`volatile-lfu`、无 AOF、无全局 WAIT）：不做 per-reserve `WAIT 1`；`meta` 保存 `server_run_id`/`gen`/`control_state`/`recovery_id`；每个 Lua 读取 `INFO server run_id`，缺失/变化置 `AUTO_RECOVERING`：leader 以 PG 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 事务结束并一致快照，三分类（两 PG 读取集合）重建（ACTIVE/UNKNOWN、窗口 SETTLED、replay 期 SETTLED）；仅初始 lease_until 有效恢复 ACTIVE，过期长调用保守 UNKNOWN（不承诺跨故障续租），dispatch 重置；真实完成证据先 PG 提交、Redis SETTLE 失败由 caller/sweep 终态证据对账；重建完成原子 READY；不通过 TTL 清空/无需人工 reset；活跃/tombstone 无被动 TTL；OOM/READONLY/CLUSTERDOWN/超时 fail-closed；208/211 无副本按不可用+自动重建记录 | 全局 `WAIT 1`；假设 noeviction/AOF/3M3R；冷却后空状态重建（TTL 清 UNKNOWN/窗口）；人工隔离/reset；降级回 PG 控制表；静默继续调用；恢复已续租长调用为 ACTIVE/承诺必续期 | 无运维、不超发/不丢窗口、不丢在途证据；恢复栅栏/三分类（两 PG 读取集合）/完成顺序闭环；证据覆盖 Runtime reserve 全 workload；leader 锁幂等 | 中：真实 Redis 6.2.20 Cluster 故障/恢复栅栏/三分类（两 PG 读取集合）/续租过期/完成崩溃验收；性能门禁验证证据成本 |
| 模型调用证据与自动重建 | 精简 `model_call_evidence`（PK=call_attempt_id；字段/两 partial 索引见 §3.5；renew 零 PG IO）；reserve 成功返回前与配置 `FOR SHARE` 同事务插入；**完成顺序/前置校验**：PG 条件 UPDATE/RETURNING 校验 tenant/attempt/actor/owner/epoch/状态/证据合法与矛盾冲突（相同结果幂等、不同结果拒绝、NOT_SENT 仅 ACTIVE+可信未派发、UNKNOWN 单调；Redis UNKNOWN/PG ACTIVE 由 PG 先写 UNKNOWN 保护）→COMMIT→Redis SETTLE 按已提交 outcome/usage；PG 失败保守保留；Redis 失败 caller 重试/崩溃后 SWEEP 对账（ACTIVE+unknown:index 轮转；无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG/未完成不重复 UPDATE/不按年龄释放/清理不早于核对；过期 ACTIVE 无 PG evidence 触发既有恢复流程，栅栏后仍缺失排除预占/释放容量，PG 失败/事务未结束/真实 UNKNOWN 不直接释放）。**恢复**：READ COMMITTED 配置行 `FOR UPDATE` 等待在途 reserve，随后新 SQL 语句读两 PG 集合（open + SETTLED retention>now UNION ALL；逻辑分窗口/重放）；仅初始 lease_until 有效恢复 ACTIVE、过期 UNKNOWN；dispatch 重置；READY；不 TTL 清空/无人工 reset | 冷却后空状态；每次续租写 PG；Redis SETTLE 后才写完成证据；无栅栏重建；REPEATABLE READ/同语句 CTE 快照漏证据；只扫 active:expiry 漏 UNKNOWN 对账；PG 先写终态不校验身份/状态/证据导致污染；UNKNOWN+NOT_SENT 绕过；旧三表/旧租约索引复制 | PG 成为恢复事实源后必须在前置条件/状态机等价；恢复栅栏对快照可见性正确；SWEEP 覆盖 UNKNOWN 防永久占用；证据干净不可被非法结算/过早清理；用户无运维/不超发/新对话可继续；证据成本由性能门禁验证 | 中：新表/完成校验/恢复栅栏/对账；若性能不达标优化字段/索引/合批而非回退清空或 renew 写 PG |
| 配置排空并发与 Lua KEYS | reserve 配置 `FOR SHARE` 持至 Redis reserve+证据提交；Console 所有影响 reserve 的变更 `FOR UPDATE` 同组行；**排空仅按既有 requires_drain**（扩容/同目标轮换/紧急停用不阻塞在途）；Lua 全部 key 显式 KEYS；reservation 存最小 routing identity 供 API renew/settle 1 次读取定位（≤2 RTT），内部 1 次主要 Lua，scripts 校验真实 lease/actor/epoch；sweep/重建批量读取+批量 Lua/种子非逐 attempt；attempt 保留 max(settled_at+最小保留期, deadline+结算宽限)，不得延期/超期新预占 | 读配置后释放锁再 reserve；Lua 派生 key；一律排空；reservation 只存 attempt 需多次往返；固定 TTL 未覆盖长 deadline；逐 attempt 网络调用 | 关闭竞态/保留业务规则；显式 KEYS 可路由/审计；往返预算匹配 | 易：锁/KEYS/映射可迁移，无兼容层 |

**技术栈**：Python 3.12 / FastAPI / SQLAlchemy 2 / asyncpg；PostgreSQL 15.5（实测无 `pg_stat_statements`/`pg_stat_io`、`track_io_timing=off`，验收用可用统计视图/慢日志 + 本地/staging EXPLAIN）；Redis 6.2.20 Cluster（生产实测 4M2R、`volatile-lfu`、无 AOF、配置不可改；本地/CI 统一 6.2.20）；Lua 标准脚本（无模块/无服务端配置依赖，`SCRIPT LOAD` 全 primary，不依赖 `WAIT`）。

### 3.3 架构设计

```mermaid
graph TB
    subgraph "Runtime Pod"
        RS["RunService / Executor"]
        MC["ModelControlService"]
        CR["ModelConfigReader<br/>PG 只读配置"]
        EV["EventBatcher / TurnCommit"]
        AU["AuditBatcher"]
        WS["WorkspaceStore / DraftLease"]
        CO["LeaderElector / Wakeup / SSE Tail"]
        RS --> MC
        MC --> CR
        MC -->|"Lua EVALSHA + 同 slot keys"| RD
        RS --> EV
        RS --> AU
        RS --> CO
        WS --> PG
    end

    subgraph "Worker Pod"
        WE["Agentic Executor"]
        TC["TaskCapacityClient<br/>Runtime API-29"]
        TE["TaskEventBatcher / Checkpoint"]
        WL["Worker leader / wake loops"]
        WE --> TC
        WE --> TE
        WE --> WL
    end

    subgraph "Console"
        CP["Probe API-17 client"]
        CD["Model Credential / Quota 管理"]
        CD -->|"ZCARD/EXISTS live index"| RD
        CP -->|"Runtime API-17"| MC
    end

    subgraph "Redis Cluster 6.2.20 (prod 4M2R, config fixed)"
        RD["模型控制 slot {tenant_id}<br/>meta(run_id/gen/cooldown) / capacity / dispatch / lease / indexes<br/>leader / wake / hint keys"]
    end

    subgraph "PostgreSQL"
        PG["控制配置/凭据<br/>runtime.run_record / runtime_snapshot(shared by tenant+content_hash)<br/>canonical_event / audit / workspace / task"]
    end

    RS -->|"facts, events, checkpoints"| PG
    AU --> PG
    WS --> PG
    CR --> PG
    TE --> PG
    WL -->|"leader lease / wake hints"| RD
    CO -->|"leader / wake hints / cancel hint"| RD
    CO -->|"indexed fallback only"| PG
```

**职责边界**

| 组件 | 职责 |
|---|---|
| Redis 模型控制槽 | 只保存同租户模型控制的实时状态、计数、租约、活跃/UNKNOWN 索引、代际/`AUTO_RECOVERING` 标记与 leader/wake 提示；不保存密钥、配置定义、正文或耐久业务事实 |
| `ModelControlService`（Runtime） | 配置 `FOR SHARE` 读+reserve+证据提交；renew 零 PG IO；settle 先 PG 条件 UPDATE/RETURNING 校验并提交终态证据+模型审计/完成事实，再 Redis SETTLE 按已提交 outcome/usage；SWEEP 批量对账过期 ACTIVE+轮转 UNKNOWN，无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、未完成 UNKNOWN 不重复 UPDATE、不按年龄释放；管理结算按授权审计→PG 证据→Redis SETTLE→结果审计；AUTO_RECOVERING 可重试、错误映射/指标；旧三表不读 |
| `ModelConfigReader`（Runtime） | PG 只读短查询：按冻结成员/凭据/额度组读当前启用、revision、key_resource_id、quota_group_id、max_inflight/rpm/tpm；不写锁、不缓存跨请求 |
| Console 模型管理 | 所有影响 reserve 配置变更 `FOR UPDATE` 串行；仅既有 requires_drain 规则时查 Redis live/UNKNOWN 并拒绝降额/换归属/换 provider/endpoint；扩容/同目标轮换/紧急停用实时生效不阻塞在途；`has_live` 校验 meta/server_run_id/READY；管理结算先授权审计绑定 action_id/目标/actor/内容，再调用 Runtime，结果审计确定性 PK 可补写 |
| `EventBatcher`/`TurnCommit` | PG 事件成组分配连续 seq、批插 `canonical_event`、一次更新 `conversation.last_seq`（删除无用 `update_time` 索引恢复 HOT，保留 API 字段语义）；组边界前 flush；提交后按会话去重唤醒（复用现有 Pub/Sub hint 模式 + 慢兜底） |
| `AuditBatcher`/write barrier | session-aware 事务归属：`RuntimeAuditWriter.record_tool_calls` 批插工具结果事务；有完成事务的 model 审计用该 session；独立/Probe 无事件事务审计按表微批已就绪请求；EgressAudit 按已有请求前后契约独立批处理；模型完成证据+模型审计同事务先提交再 Redis SETTLE；entry 入队前稳定 ID、低并发直接 flush、有界背压、caller 等待提交、坏行回退单条隔离、关闭 drain；主事务持锁时不得调用 AuditBatcher；无 Redis 队列/双写/补偿链、移除未接线 EgressAuditSpool |
| 事件/TaskEvent 组边界 | Run `EventBatcher.submit_group` 与 Task `TaskEventBatcher.submit_group` 缓冲同回合非 delta 事件按边界 flush；**副作用前先提交意图/前置事件（tool.started/operation/model.started）；完成边界原子提交结果+审计+完成事件；副作用后崩溃按既有 ToolOperation/result inbox/lease recovery 处理，不重放未知非幂等副作用**；delta/SSE 不延迟；失败整组回滚；提交后按会话/执行去重唤醒；协议见 §3.6 |
| `SkillOutputArtifactRegistrar` | `register` 单事务：按唯一表达式索引查同 Run 同路径同 checksum；未命中写文件后 `INSERT ... ON CONFLICT DO NOTHING RETURNING`，冲突回读已有行并删除本次多余文件/或复用；无两次 session/commit；产物交付/下载面不变 |
| `ModelCallEvidenceStore` / `ModelControlRecovery` | 精简证据（PK=call_attempt_id；字段见 §3.5；不存 dispatch 历史/实时计数/续租）；reserve 返回前同短事务插入提交；完成在 PG 短事务校验/条件更新终态/outcome/usage/retention_until（身份/状态/证据合法/矛盾拒绝/幂等相同结果）后 Redis SETTLE；恢复 leader 以 READ COMMITTED 配置行 `FOR UPDATE` 等待在途 reserve 事务，随后新 SQL 语句读两 PG 集合（open + SETTLED retention>now UNION ALL，复用 open/settled_retention 索引）并逻辑分窗口/重放；PG 证据 UNKNOWN 标记先于 Redis UNKNOWN；释放 PG 锁后分批种子（仅初始 lease 有效 ACTIVE、过期 UNKNOWN、replay-only 紧凑墓碑/reservation、dispatch 重置）；失败/失约幂等重做；无人工 reset |
| `ConsoleDraftTestOccupancy` | Console 拥有 `control.skill_draft` 专用占用字段（同草稿行锁）；内部 acquire 短事务锁行校验未删/无未过期占用、写 owner/execution/run/`expires_at`（基于覆盖获取归档/解包/workspace/命令/差异/回写/释放的绝对操作期限+安全裕量）并返回归档；Runtime 执行前检查剩余时间、超时停止，不持 PG 事务跨 Shell、无高频续租；release compare-token；delete/archive 同锁检查活跃占用→`DRAFT_TEST_BUSY`，过期按 PG 时钟回收；无 Redis draft lease |
| `Checkpoint/Clock/Renew` | `TaskCheckpointStore.persist` 单事务取号+插行（不更新 `last_checkpoint_id`/不重复 `FOR UPDATE`）；`_write_checkpoint` 折入 `max(seq)`；心跳/投递/控制/续租 `database_now` 折入同语句保持 PG 时钟；模型 reserve 配置读取 `FOR SHARE` 持至 Redis+证据提交，续租/结算只读 Redis+证据幂等完成 |
| 读路径收尾 | `conversation_recency_key()` 保持 `USER_MESSAGE.create_time` 语义并用 partial 索引；`_tail_stop` 按共享追尾通道/活跃 Run 集合批量查终态；取消探测按进程活跃集合批量查询；`NotificationPublisher` 单次管道/Lua 顺序执行 SET→PUBLISH；`MessageDeliveryPump` 折叠时钟；`ControlDispatcher` 消除空 cursor 双查询并改用 PG 时钟；`memory_cache` scope version 保持实时 |
| `WorkspaceStore` | workspace acquire+quota 与 finish 两短事务；Draft Shell 测试占用改由 Console PG 短事务（见 `ConsoleDraftTestOccupancy`），workspace 文件 lease 仍按 execution 独立短事务 |
| Worker/ Runtime 协调器 | 纯维护/清理循环用 Redis leader lease；工作领取/投递/追尾保持多 Pod 竞争，由 durable 提交后的轻量 wake hint（Pub/Sub/本地 event）+ 有界 PG 慢兜底驱动；`runtime_queue_depth`/`task_queue_depth` 等 HPA 指标每 Pod 发布 |
| `RuntimeSnapshot` 共享存储 | `(tenant_id, content_hash)` 唯一不可变内容行；写时 `ON CONFLICT` 复用并校验内容；读路径按 `(tenant_id, snapshot_id)` 取所需列；清理按 Run/Continuation/MemoryJob 引用保护（§3.5） |

**外部依赖清单**

| 外部系统 | 依赖类型 | 协议 | 超时/降级策略 |
|---|---|---|---|
| PostgreSQL | 事实/配置/审计/执行权 | SQL/asyncpg/SQLAlchemy | 事务/行锁权威；瞬态连接失效在 checkout 层恢复；不可用按既有错误码失败，不降级为 Redis 事实 |
| Redis Cluster | 模型实时控制/leader/wake/hint | RESP3/RESP2、Lua `EVALSHA`（显式 KEYS）、Pub/Sub、ZSET/HASH | 超时短且有界；模型控制 fail-closed + `AUTO_RECOVERING` 证据自动重建/UNKNOWN 保留；提示不可用降级为 PG 慢兜底；leader 不可用维护循环跳过并告警 |
| Console 内部服务 | 模型/凭据解析 API-09、平台设置、排空检查 | HTTP 内部服务身份 | 既有超时/重试/错误码；凭据解析失败按未发送释放预占（best effort），不继续上游 |

**后台循环分类与唤醒来源**

| 单元 | 循环/入口 | 模式 | 触发/兜底 | 说明 |
|---|---|---|---|---|
| Runtime | `continuation pump`、late result pump | 多 Pod 竞争 + 按 topic 轻量 wake hint + 慢兜底 | 仅在具体 durable 写入提交点发布 `continuation` / `late_results` topic hint（结果入箱/任务结果/continuation ready/等待提交等），**不接通用 canonical event 提交唤醒**；每进程有界慢轮询兜底 | 领取本身仍走 PG claim/lease CAS；hint 丢失不丢任务；按 topic 过滤避免跨泵/跨 Pod 放大 |
| Runtime | `memory supervisor` job claim、`learning jobs` | 多 Pod 竞争 + topic wake + 慢兜底 | `memory` topic 仅在 `memory_job_enqueue` 新增成功入队后发布、只触发 job claim；`expire_memories`/`expire_confirmations` 纯维护按本地 monotonic 维护节拍（复用既有轮询节拍）执行且仅在维护节拍内 leader-only；同周期大量 memory hint 不增加 leader 申请/过期扫描；`LearningJobRunner` 保持独立轮询不接入 RuntimeWakeupHint；保持现有并发槽 | **不能 leader-only**：工作领取多 Pod 才能保持吞吐；仅 `expire_memories`/`expire_confirmations`/learning scheduler 等纯维护 leader-only；非 leader skip 不逐 tick 打 INFO 日志 |
| Runtime | `reaper`、`deadline/queue deadline sweep`、`execution slot/reclaim` | deadline/reaper leader-only（短 TTL）；execution slot 每 Pod 本地 | leader lease 到期切换；本地槽位监督只查本实例 owner 的活跃 Run | 单 Pod 有界维护；执行槽只处理本地活跃集合，无活跃时不建 session |
| Runtime | 模型控制自动恢复 | 每租户/槽 leader-only（Redis 重建租约 + PG READ COMMITTED 配置行恢复栅栏） | Lua 检测控制态异常置 AUTO_RECOVERING；leader 先 `FOR UPDATE` 等待在途 reserve 短事务，**另起新 SQL 语句**（READ COMMITTED 语句快照）读两 PG 集合（open + SETTLED retention>now UNION ALL）并逻辑分窗口/重放；释放 PG 锁后分批种子（仅初始 lease 有效 ACTIVE、过期 UNKNOWN、replay-only 紧凑标记、dispatch 重置、PG UNKNOWN 标记先于 Redis UNKNOWN）；原子 READY；重建中 fail-closed；leader 失约下一 leader 幂等重做 | 无人工 reset；按批读/种子不逐 attempt；不恢复已过期续租调用为 ACTIVE；不对 UNKNOWN 按年龄释放 |
| Runtime | `message delivery pump`、`control dispatcher` | 多 Pod 竞争 + topic wake hint + 慢兜底 | 分别只在 `message_delivery`/`ToolControlOutbox` 提交点发布 `delivery` / `control` topic hint；复用现有进程内 hub + Redis Pub/Sub topic hint；保留慢轮询；`MessageDeliveryPump.claim_due` 将 `database_now` 折入 claim/settle SQL；`ControlDispatcher.claim` 使用 PG 时钟且 cursor 为空时不二次扫描 | 发送/控制仍按 PG 租约/行锁取得执行权；wake 失败只增延迟；`NotificationPublisher` SET+PUBLISH 同连接单次往返保持先写水位后发布；不因 canonical event 提交触发 |
| Runtime | `retention`/`webchat` 清理、task artifact cleanup | leader-only | leader lease；有界批处理；Redis 不可用跳过并告警 | 避免 8 副本重复扫描大表/文件系统；每批确认 leader |
| Runtime | `capacity metrics` | 每 Pod 发布（HPA 需要） | 每 Pod 按节拍执行合并后的查询并暴露 gauge | 不 leader-only：HPA 使用 `Pods/AverageValue`（`runtime_queue_depth`、`runtime_oldest_queue_age_seconds`）；把查询合并并靠索引降低开销 |
| Runtime | `EventTailHub` / SSE 尾随 | 按订阅会话共享追尾 | 提交后按会话合并 wake hint；共享 channel 读 PG 分页/水位；空闲兜底批次按共享 channel/活跃 Run 集合一次批量查 `SELECT id,status FROM run_record WHERE tenant_id=... AND id=ANY(...)`（单进程一次而非每订阅者/每空批各查），终态事件/取消/完成即停；订阅为空不查询；重连按游标回放 | 订阅共享同一尾读与终态判定；不按订阅者逐次查 RunRecord；批量查询间隔由设置定义且有界 |
| Runtime | `cancel` / `lease lost` 检查 | 每进程批量兜底 + 本地/Redis 提示 | 取消写入后发布 hint/取消 key；每进程批量查询本地活跃 Run 的 `cancel_requested`/失约（仅活跃集合）；不再逐 Run 每秒查 Redis EXISTS/PG | hint 即时触发，兜底有界批查；执行权仍由 PG 复核 |
| Worker | `worker.claim`、`delivery`、`message_outbox`、`results` | 多 Pod 竞争 + wake hint + 慢兜底 | 任务提交/终态/结果写入后发布轻量 hint；保留既有 supervisor stale 判据 | PG claim/owner/epoch 权威；不引入持久 token 队列/通用 WakeupBus |
| Worker | `queue_depth`、`scheduler fire`、`scheduler deadline`、`async_sweep`、`human_timeouts`、`schedule_retention`、`state_gauges`、`workspace_maintenance` | `queue_depth`/`state_gauges` 每 Pod 发布（HPA）；其余维护类 leader-only（`workspace_maintenance` 有界批） | 节拍/下一到期时间；维护循环每批确认 leader；`task_queue_depth` 由 claimer 每 Pod 发布 | 不能把 `queue_depth` 改成 leader-only（HPA 依赖每 Pod series）；leader 仅覆盖纯维护扫描 |
| 公共 | `wake` 发布与消费 | 按封闭 topic 发布轻量 Pub/Sub/本地事件 hint | topic 仅 `continuation`/`late_results`/`control`/`delivery`/`memory`；本地按 topic 维护 waiter 集合；Redis 单 Pub/Sub 连接携带 topic（或同连接多 topic 订阅），提交后合并 pending topics 再发布；无持久业务状态；提示丢失由慢轮询兜底；Redis 失败只告警 | hint never 决定状态/权限/是否执行；禁止全局广播把事件提交同时唤醒所有泵；不建持久 token 队列/通用 WakeupBus |

**WakeHint 提交语义、真实写入点与维护节拍（v0.11）**

- 发布不变量：只在**最外层事务成功提交**后发布 topic；嵌套 SAVEPOINT 的 `after_commit`（`nested=True`）不得提前发布或消费 pending；事务回滚清空该事务的 topic；同一事务同一 topic 只发布一次；Session 复用进入新事务前清理；发布时先交换/快照 pending topics，发布期间新到达 topic 保留到下一批，不得被覆盖。优先在嵌套事务成功退出后再登记 topic，不引入复杂事务状态管理器。
- 真实写入点（只在发生实际状态变化且外层提交成功后 arm）：`tool_result_receipts` 普通 Run 结果使 continuation 可领取→`continuation`，迟到 Run 结果进入 inbox→`late_results`，等待时已有可消费结果→`continuation`；`continuation_service` `saved.ready=True`→`continuation`；`message_delivery` 新增 deliverable row→`delivery`；`operations` 插入 `ToolControlOutbox`→`control`；`memory_job_enqueue` 新增成功→`memory`。重复回执且无状态变化、无关 canonical event、memory 入队冲突未新增、事务回滚→不唤醒。`LearningJobRunner` 保持独立轮询，不接入 RuntimeWakeupHint。
- 维护节拍：`MemorySupervisor` 收到 `memory` hint 只立即尝试 claim job；只有本地 monotonic 到达维护间隔时才申请 leader 并执行 expiry/confirmation 清理；维护节拍复用既有轮询配置，不新增后台任务或配置。

**连接池与读路径实现约束**

- **P0：三个服务 `infrastructure/db.py` 去掉每次 checkout 的 `pool_pre_ping=True`**（asyncpg 方言的 ping 会为每次池 checkout 隐式 `BEGIN → 空查询 ; → ROLLBACK`；生产空闲采样已见 `xact_rollback≈155/s`、`xact_commit≈32/s`，本地 baseline 约 7.3k 对额外事务）。共用空闲感知池（放 `muad_common` 便于 Runtime/Worker/Console 复用）：记录连接归还时刻，仅对**空闲超过阈值/回收周期**的连接在 checkout 时做 `SELECT 1` 或重建，新建/刚归还连接不额外 ping；探活失败丢弃连接并重试一次 checkout；查询过程中已提交/执行业务 SQL 的连接异常原样上抛，不自动重写/重放。新增设置由 `SharedSettings` 持有并登记 `docs/configuration-inventory.csv`。测试用真实 PG 断开空闲连接后验证恢复、正常热 checkout 无额外 `SELECT 1/事务`。
- 读路径收敛：`RunService.get_run` 拆窄 Run 事实查询与 wait summary，Gateway 取消归属核验只取 owner/status 必要列，不加载完整 `RuntimeSnapshot`；`execution_checkpoint` 只 `select(policy_json)`（可与 `RunContinuation` 查询合并）、`memory_job_enqueue`/`memory_jobs`/`memory_job_effects`/`memory_consolidation_effects`/`operations`/`learning_case_runner`/`materialization` 按需只 select 实际使用列；生产 `runtime_snapshot` 平均约 24KB/行（TOAST 占 37MB），禁止读取不需要的 JSONB 列；`load_history` 合并重复摘要/尾部/锚点查询并去掉 `payload_json` 全量装载中不需要的列；`_read_previous_exchange` 走 `payload_json->>'message_id'` 表达式 partial index；`_inherit_unverified_writes` 走与 JSONB 谓词/事件类型匹配的 partial/表达式索引；清理/过期查询按 §3.5 索引表匹配谓词，禁止为“以后可能用”保留无用索引。
- **Lua 显式 KEYS、routing、对账与 Redis 往返预算约束**：所有脚本访问 key 由 contracts 生成显式 KEYS 并校验同 slot；脚本内禁止动态拼 key；SCRIPT LOAD 覆盖全部 master；INFO server/TIME 不占 key；不依赖 WAIT。reservation:<id> 存最小 routing identity（attempt_id、owner_type/owner_id、deployment_id、key_resource_id、quota_group_id、credential_id、workload、Task actor/路由最小身份）；API-17/29 renew/settle 先读映射 1 次再用返回身份构造显式 KEYS 调 1 次主要 Lua（≤2 Redis RTT）；内部 allocation context reserve/renew/settle 各 1 次主要 Lua；Lua 校验真实 lease epoch/owner/actor/state。sweep：ZSet/unknown:index 按批取 ids→批量读 routing/lease identity→按 PK 批量查 PG evidence→按批构造显式 KEYS 调 Lua/对账；无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG；未完成 UNKNOWN 不重复 UPDATE；不逐 attempt 网络/PG 往返；recovery 按批读 PG/分批种子。
- **模型最小执行证据、PG 终态前置校验、完成顺序与 READ COMMITTED 恢复约束**：reserve 返回 allocation/发上游前提交精简证据（配置 `FOR SHARE` 同短事务；PK=call_attempt_id；含 Task actor/初始 lease_until/deadline/资源；不存 dispatch 历史/计数/续租）；证据失败 release_unsent 并拒绝，绝不发上游；renew 零 PG IO。**PG 终态提交前校验（PG-27）**：完成结果先进入 PG 短事务，用条件 UPDATE ... WHERE tenant/attempt/owner/actor/epoch/状态/证据合法 RETURNING 提交终态/outcome/usage/retention_until（同结果幂等回放，不同结果/矛盾结算拒绝且 PG 不变；SUCCEEDED/FAILED 需完成证据；NOT_SENT 仅 state=ACTIVE 且可信未派发证据；**Redis/PG UNKNOWN 不得被陈旧 ACTIVE 覆盖**：sweep/mark/恢复先提交 PG evidence UNKNOWN 再改 Redis UNKNOWN，PG 更新失败则不置 Redis UNKNOWN/保持 fail-closed；UNKNOWN→SETTLED 单调不可逆）；模型审计/完成边界事实与证据同事务（session-aware；主事务持锁不调用 AuditBatcher）；COMMIT 后才 Redis SETTLE 按已提交 outcome/usage 幂等；PG 失败保守保留；Redis 失败 caller 重试、崩溃由 SWEEP 对账。**SWEEP 对账（PG-26）**：SWEEP 合并过期 ACTIVE 与 `unknown:index` 有界轮转 UNKNOWN，批量按 PK 查 PG evidence；有终态则幂等内部对账释放（NOT_SENT 仅受信内部证据；公共 API 仍拒 UNKNOWN+NOT_SENT）；无终态保守保留；无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG；未完成 UNKNOWN 不重复 UPDATE；不按年龄释放容量；evidence 清理必须在必要核对之后，Redis lease 仍 ACTIVE/UNKNOWN 或不可用则跳过清理。**恢复栅栏（PG-25/29）**：`AUTO_RECOVERING` 下 leader 使用 **READ COMMITTED 事务**，先按固定顺序对配置行 `FOR UPDATE` 等待在途 reserve 短事务结束，**随后另起一条 SQL 语句**（不使用 REPEATABLE READ/同语句 CTE）以新语句快照读取两个 PG 集合：`state IN (ACTIVE,UNKNOWN)` UNION ALL `state=SETTLED AND retention_until > recovery_time`（一条 SQL 同快照，复用两 partial index，无额外 issued_at 索引/不重复窗口扫描；逻辑分窗口/重放两类），大数据量有界流式读取；COMMIT/释放 PG 锁后分批种子 Redis（ACTIVE 仅初始 lease_until>now 恢复，过期保守 UNKNOWN；PG evidence UNKNOWN 标记先于 Redis UNKNOWN；replay-only 只恢复紧凑 tombstone/reservation 映射；dispatch 重置）；重建期间 fail-closed，原子 READY；无 TTL 清空/无人工 reset；leader 失约幂等重做。 **缺失证据分支（v0.7）**：SWEEP 过期 ACTIVE 按 PK 查无 PG evidence 时不直接释放/不转 UNKNOWN，触发既有租户恢复流程（AUTO_RECOVERING + READ COMMITTED 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 事务结束并重查）；栅栏后仍无证据（未提交证据绝不允许返回 allocation/发上游）则在重建中排除该预占/释放容量；PG 查询失败、事务尚未结束、证据存在（含真实 UNKNOWN）均不得直接释放；不新增表/索引/后台任务/正常路径 IO。
- **配置并发与排空协议**：Runtime reserve 读取当前配置的短 PG 事务对容量相关配置行（`model_definition`/`model_deployment`/成员关系/`model_credential`/`model_quota_group`）`FOR SHARE`，并保持到 Redis reserve 返回及证据提交（只跨一次有界 Redis RPC，不等待模型/Shell）；Console 所有影响 reserve 的配置变更按全局固定顺序 `FOR UPDATE` 锁同组行；**排空与行锁分离**：仅既有 `requires_drain` 规则成立时（降 `max_inflight`、收紧 RPM/TPM、换额度归属、换 provider/endpoint）在锁内检查 Redis live/UNKNOWN 并要求无占用；扩容、同目标密钥轮换、紧急停用按既有语义仅用行锁串行、不因在途调用拒绝/阻塞；共享锁间并发兼容，不串行化普通 reserve；Console 低频与短 RPC 互斥。
- **Draft Shell 短路事务与期限约束**：不得在 `session.begin()`/advisory xact lock/session lock 内跨 Shell 执行；Console `control.skill_draft` 专用占用字段由 acquire/release/delete/archive 短事务对同草稿行 `FOR UPDATE` 维护；acquire 与返回草稿归档同事务；占用期限由**完整受保护操作链**（获取归档、解包、workspace 准备、命令执行、差异扫描、回写修改、释放）的绝对 deadline + 安全裕量决定，Runtime 在命令启动前检查剩余时间、把 timeout 收紧到剩余预算并保证超时能停止执行；不得只按 shell timeout+裕量；不新增高频 PG 续租；执行期间不持 DB 事务/连接；过期按 PG `now()` 判定回收；Runtime 经内部 HTTP 调 Console，不写 Console schema；移除 Redis draft lease/TTL 依赖。
- **事件微批等待、副作用/审计事务归属约束**：EventBatcher/TaskEventBatcher 只对已经提交且可合并的并发请求做微批等待（跨 Run 已就绪可合批，保留适当收益），`submit_group` 一次提交整个边界组、不等待串行生产者下一次提交，低并发/无其他就绪直接 flush，`flush_now`/首边界事件不入窗口；Run/Task 在工具/模型等外部副作用前先提交意图/前置事件（**仅已有 ToolOperation 的异步工具维护既有 intent；同步执行路径沿用既有事件/结果边界，不新增 ToolOperation 操作行**）；完成边界将结果/审计/完成事件按调用方事务原子提交；模型完成证据优先与模型审计同事务先 PG 提交，再 Redis SETTLE；副作用后崩溃按既有 ToolOperation/result inbox/lease recovery，不把未提交结果当已无副作用；delta/SSE 不延迟。**AuditBatcher 事务归属**：接受调用方 AsyncSession 做批写——同一工具回合多 ToolCallAudit 直接批插到工具结果事务；已有完成事务的 model 审计用该事务；独立模型调用/Probe 无事件事务审计由 AuditBatcher 合并已就绪请求；EgressAudit 按请求前后审计契约独立批处理；entry 入队前稳定 ID（重试/不确定复用）、同表分类、低并发直接 flush、有界背压、caller 等待提交、坏行回退单条隔离、关闭 drain；主事务持有行锁/未提交时不得调用 AuditBatcher；无 Redis 审计队列/双写/补偿链，移除未接线 EgressAuditSpool；Event/TaskEvent/Audit 不共用 GenericBatchWriter。
- **Snapshot 引用锁约束**：引用创建事务（RunRecord/RunContinuation/MemoryConsolidationJob）对目标快照行 `FOR KEY SHARE` 直至引用写入提交；清理 `FOR UPDATE SKIP LOCKED` 候选行后在同一事务按三类引用（**含软删引用行保守计入**）`NOT EXISTS` 检查再**物理删除**；创建/清理竞争时创建方可按 `(tenant_id, content_hash)` 重试/重建；旧 `snapshot.run_id` 依赖全部改 `(tenant_id, snapshot_id)`。
- **性能硬门禁与正常 IO 预算约束**：实施完成后按 NFR-PERF-01 同环境重复 A/B 并归档原始数据/分项；单位成功请求 PG 总 IO 必须明显下降，主要场景吞吐/成功率/关键延迟无重复退化；近零/噪声项单独解释，必要 evidence/锁分项局部上升计入总成本不机械判失败，低/高并发延迟预算分别解释，Redis 故障与正常性能分开评价；正常 IO 预算：配置+evidence 1 PG 短事务+1 Redis Lua、renew 0 PG+1 Lua、完成 1 PG 短事务+1 Lua、API 续租/结算 ≤2 Redis 往返；195 次调用相关 SQL 理想估算 2,535→780（-69.2% 仅估算，不代表物理 IO 同比例，实际 A/B 复测）；证据表测完整 INSERT/UPDATE/清理 WAL/索引体积/HOT（ACTIVE→SETTLED 必有 partial index 切换，一次生命周期一次，不为此拆表）；不得靠少审计/事件/功能/并发掩盖；可重复退化修复后才可完成 TASK。
- **快照共享实现约束**：`RuntimeSnapshot` 写路径按 `(tenant_id, content_hash)` 复用共享行，读路径按 `(tenant_id, snapshot_id)` 获取并只取所需列；所有旧 `snapshot.run_id` 归属校验改为 `(run.tenant_id, run.snapshot_id)`（详见 §3.5）。

### 3.4 模型与不变量

**核心对象与唯一事实源**

| 对象 | 唯一事实源 | 所有权 / 读写方 |
|---|---|---|
| 模型定义/成员/凭据/额度组配置 | PG `control.model_definition/model_deployment/model_credential/model_quota_group` | Console 写；Runtime/Worker 通过内部解析/实时只读读 |
| 模型实时容量/调度/租约/尝试幂等 | Redis 同租户 hash tag slot；无 PG 副本 | Runtime `ModelControlService`（API-17/29 与 Run/Memory/Probe 共用）写；Console 只读排空索引 |
| 模型调用不可变审计 | PG `runtime.model_invocation_audit` | Runtime 写（批写/边界提交），Console/审计查询读 |
| 模型调用最小执行证据 | PG `runtime.model_call_evidence`（PK=call_attempt_id；含 reservation_id、owner/资源身份、Task actor、workload、reserved_tokens、issued_at、初始 lease_until、deadline_at、state/outcome/usage/retention_until；PG state=UNKNOWN 先于 Redis UNKNOWN；不存 dispatch 历史/实时计数/续租） | Runtime 在 reserve 返回前写、PG 终态前置校验/条件更新; `ModelControlRecovery` READ COMMITTED 恢复栅栏新语句读两集合；SWEEP 批量按 PK 对账；Console 管理审计只读；不是 Redis 同步副本/旧三表 |
| Run/Task 执行权与状态 | PG `runtime.run_record`、`task.task_execution`（lease 字段保留在原表，不新建窄表） | PG claim/lease CAS 为唯一权威；Redis 只做提示 |
| 会话 canonical 事件 / seq | PG `runtime.canonical_event` + `conversation.last_seq` | Runtime EventBatcher 写；所有历史/追尾读 |
| Runtime/Task 快照 | PG `runtime.runtime_snapshot`（租户内按 `(tenant_id, content_hash)` 共享不可变完整内容行；Run/Continuation/MemoryJob 通过 `snapshot_id` 引用） | Runtime 写入/共享；所有读路径按 `(tenant_id, snapshot_id)` 读取并按需列投影；保留清理只删无引用超期行 |
| Workspace/草稿测试数据互斥 | PG workspace 元数据/lease + 文件系统；**草稿并发占用在 Console `control.skill_draft` 专用字段（PG 短事务行锁）** | Runtime/Worker 写 workspace；Console 拥有草稿占用/删除/归档权威；revision CAS 为草稿写回权威 |
| Leader 租约/唤醒提示 | Redis（可重建提示，不承载事实） | 各部署单元进程；PG durable 状态最终兜底 |

**状态迁移**

| 当前状态 | 触发 | 目标状态 | 守卫条件 |
|---|---|---|---|
| 无租约 | `reserve` Lua + 证据提交 | `ACTIVE` | 先校验 `INFO server` `run_id` 与 `meta.server_run_id` 匹配且 `control_state=READY`；attempt 不存在；候选可执行且容量/rpm/tpm 窗口允许；写 lease/capacity/dispatch/索引 + epoch=1；返回 allocation/发上游前提交 `model_call_evidence`；不执行 `WAIT`/副本 ACK |
| `ACTIVE` | `renew` Lua | `ACTIVE` | epoch/owner 匹配；state=ACTIVE 且 `lease_until > now`；新期限 = `max(old, min(now+lease_ttl, stored_deadline))`，不越过冻结绝对期限 |
| `ACTIVE` | `settle(NOT_SENT)` | `SETTLED` | PG 前置校验 state=ACTIVE+可信未派发证据+identity 匹配，条件 UPDATE/RETURNING 提交终态后才 Redis SETTLE（Redis SETTLE 按已提交 outcome/usage）；若 PG/Redis 已 UNKNOWN 或状态不匹配/陈旧 ACTIVE 覆盖拒绝，不改 PG；重复相同结果幂等，矛盾结果拒绝 |
| `ACTIVE` | `settle(SUCCEEDED/FAILED + 完成证据)` | `SETTLED` | 释放在飞；窗口请求保留；有 usage 时窗口 token 替换为实际 usage，无 usage 保守保留；禁止 `UNKNOWN` 声称完成 |
| `ACTIVE` | `settle(UNKNOWN/无证据)` 或超时清扫 | `UNKNOWN` | 不释放容量；移除活跃/工作负载索引、加 unknown 索引/上限；**PG first**：先将 PG evidence state ACTIVE→UNKNOWN 条件提交（失败则不置 Redis UNKNOWN/保持可重试），再 Redis mark_unknown；Redis UNKNOWN/PG ACTIVE 构造通过此顺序消除；UNKNOWN 上禁止外部 API NOT_SENT；不按年龄自动释放 |
| `UNKNOWN` | `settle(完成证据)` | `SETTLED` | 同证据分支；迟到结算幂等；发送结果未知不自动重发由既有上层语义约束 |
| `SETTLED` | 重复 settle/renew/reserve 重放 | `SETTLED`（回放） | 重复 settle 返回 released=false，不再扣减；renew 拒绝；tombstone 保留至 `max(settled_at+最小保留期, deadline_ms+结算宽限)`；窗口内同 attempt 幂等、不得以更晚 deadline 延长/超过原 deadline 拒绝进入新预占；清理后 renew/settle 显式 `MODEL_CALL_LEASE_LOST`，窗口外不得复用 attempt id |
| `UNKNOWN` | 真实完成证据/管理结算/内部证据对账 | `SETTLED` | PG 条件更新校验 identity/epoch/owner/actor/证据合法且 state=UNKNOWN（完备证据；普通 API 仍拒 UNKNOWN+NOT_SENT；内部证据对账允许终端 NOT_SENT 证据）；管理结算按 Console 授权审计→PG 证据终态→Redis SETTLE→结果审计；单调 SETTLED 不逆转；Redis 按已提交 outcome/usage 释放 |
| 任意控制态 | Lua 检测到 `meta` 缺失/`server_run_id` 不一致/控制态丢失 | `AUTO_RECOVERING` → READ COMMITTED 恢复栅栏重建 | 写当前 run_id/gen/control_state=AUTO_RECOVERING；leader 用 READ COMMITTED 配置行 `FOR UPDATE` 等待在途 reserve 事务结束→**新 SQL 语句**读取两 PG 集合（open ACTIVE/UNKNOWN UNION ALL SETTLED retention_until>now；逻辑分窗口/重放）→释放 PG 锁→分批种子 Redis（仅初始 lease 有效恢复 ACTIVE；过期/未知保守 UNKNOWN 并 PG UNKNOWN 标记先于 Redis UNKNOWN；窗口聚合；replay-only 紧凑墓碑/reservation；dispatch 重置）；PG 已终态证据优先对账释放；READY 后新 reserve 原子计数；无 TTL 清空/无人工 reset；leader 失约幂等重做 |
| 重建完成 | 恢复栅栏一致快照后分批种子完成 | READY | leader 持恢复栅栏读快照→释放 PG 锁→AUTO_RECOVERING 下分批种子（新 reserve 因状态不 READY 不会成功/写证据）→`REBUILD_FINISH` 校验完成标记并原子切 READY；READY 后成功的 reserve 由 Lua 原子写入容量/lease 并随后提交证据；不复制旧 Redis 控制态、不恢复已过期续租调用为 ACTIVE |

**不变量**

| 不变量ID | 约束 | 违反时的行为 / 处理 | 验证方式 |
|---|---|---|---|
| INV-01 | 任一容量资源 `inflight` 与窗口计数与 ACTIVE+UNKNOWN 租约/当前窗口一致，绝不超上限 | Lua 返回 `MODEL_CAPACITY_UNAVAILABLE`；不得先调上游后拒绝；容量状态不一致视为控制态损坏，AUTO_RECOVERING/自动重建 fail-closed | Redis Lua 状态机集成/并发测试；S-02/S-03/B-02 |
| INV-02 | 同一 attempt 冻结身份/owner/actor/epoch/原 deadline 不可改变；PG evidence 终态单调且只有通过身份/状态/证据合法性校验的结算才能写入；相同结果幂等、矛盾拒绝；外部 API 拒 UNKNOWN+NOT_SENT（内部受信证据对账例外） | 身份冲突/期限延长 `MODEL_CALL_LEASE_LOST`/`MODEL_WAIT_TIMEOUT`；条件 UPDATE/RETURNING 不匹配不改 PG；Redis UNKNOWN/PG ACTIVE 由 PG-first UNKNOWN 标记保护；重复 settle 不二次扣减 | 单元/集成测试 E-01/E-02/E-07/E-08/E-09/E-10/B-01 |
| INV-03 | 模型控制 Redis key 不包含 Credential、明文/指纹、消息正文；所有 key 同租户同 slot | 代码审查/测试扫描 key 值；跨 slot key 构造直接拒绝；发现泄漏按 secret spec 阻断 | contracts 测试 + Redis key 内容断言 + Secret canary |
| INV-04 | 每次 reserve 使用实时 PG 配置读取；禁用/轮换/降额后下一次预占立即拒绝或按新上限 | 读不到/版本不一致 `CREDENTIAL_MISSING/MODEL_CREDENTIAL_CHANGED/MODEL_DISABLED`；不把旧配置放 Redis 掩盖 | 集成测试 S-05/E-01 |
| INV-05 | canonical 事件只在 PG 提交成功后产生 seq/可见；同组连续、无重复/丢序 | 批事务失败整组回滚并报错；唤醒失败只降级补查；idempotent source_event 复用原 seq | EventBatcher 事务/故障测试 E-04 |
| INV-06 | 快照共享行不可变、content_hash 覆盖全部冻结列，完整内容不丢；`(tenant_id, content_hash)` 唯一仅作共享索引；引用创建持有快照行 `FOR KEY SHARE` 至引用提交，清理 `FOR UPDATE` + 三类引用（含软删行保守计入）`NOT EXISTS` 后物理删除；读路径不依赖 `snapshot.run_id` | 写入冲突读回逐列校验，不一致中止/告警；不删仍被 Run/Continuation/MemoryJob 引用的行；并发创建/清理由行锁串行，失败方按 hash 重试 | snapshot 集成/并发/迁移测试 S-09/B-06 |
| INV-11 | Redis 模型控制态绑定 `INFO server` `run_id`/代际；`volatile-lfu` 下活跃/tombstone key 无被动 TTL；生产配置不可改不使用全局 `WAIT`；Lua 全部 key 显式 KEYS 且同 slot | `run_id` 变化/控制态丢失→`AUTO_RECOVERING` 自动由证据重建、不 TTL 清空、不人工 reset；OOM/READONLY/CLUSTERDOWN 显式失败；208/211 无副本记录控制面不可用并自动重建；显式 KEYS 契约失败拒绝执行 | Redis 6.2.20 Cluster 故障注入 + Lua/证据重建/KEYS 契约测试 S-03/S-04/B-01/E-01 |
| INV-12 | 模型调用返回 allocation/发上游前已提交精简 PG 证据；renew 零 PG IO；PG 终态先条件校验/提交（READ COMMITTED 恢复读两 PG 读取集合）；完成证据+审计完成后才 Redis SETTLE；恢复栅栏 READ COMMITTED 新语句读快照、仅初始 lease 有效恢复 ACTIVE、过期 UNKNOWN；三分类（两 PG 读取集合）逻辑由两 PG 读取集合取得；UNKNOWN 对账覆盖 ACTIVE+unknown:index 轮转，无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、不按年龄释放、evidence 清理不早于核对 | 证据失败→不发上游；PG 校验失败/矛盾→PG 不改/不发 REDIS；Redis SETTLE 失败由 caller/SWEEP 证据对账；重建失败/失约幂等重做；不恢复所有续租调用/不丢在途证据 | 真实 PG/Redis 故障注入 E-05/E-06/E-07/E-08/E-09/E-01/B-01/B-05 |
| INV-13 | 配置读取/所有影响 reserve 的 Console 变更通过 PG 配置行锁串行；排空仅按既有 requires_drain（扩容/同目标轮换/紧急停用实时生效不阻塞）；Draft 短事务专用字段且占用覆盖完整绝对期限；管理结算授权审计先于不可逆释放、同 action_id 绑定 tenant/actor/attempt/操作/证据摘要/override 且内容不一致拒绝、结果审计确定 PK 可补写；同步工具不新增 ToolOperation | 锁超时/Redis 失败显式可重试；无锁外旧配置预占；不扩大排空阻塞；Draft 启动前剩余预算/超时停止/过期回收；授权失败不释放；事件完成/审计 session 归属 | S-05/S-08/E-03/E-11/E-12/E-10/B-01/B-06 |
| INV-14 | PG 终态证据写入前置校验（tenant/attempt/owner/actor/epoch/state/证据合法性/矛盾结果）；同 action_id 授权绑定一致；SWEEP 对账覆盖 ACTIVE+UNKNOWN 轮转且不按年龄释放；evidence 清理不早于必要核对且 Redis 仍占用/不可用跳过；恢复栅栏 READ COMMITTED 新语句可见锁等待期间已提交证据 | 非法/矛盾结算拒绝且 PG/Redis 容量不变；无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG/不重复 UPDATE；对账占用无陈旧清理；READ COMMITTED 而非 REPEATABLE READ/同语句 CTE 防止漏证据 | S-03/S-04/E-05/E-07/E-08/E-09/E-10/E-12/B-01/B-06 |
| INV-07 | Run/Task 执行权与终态仍以 PG CAS/行锁为准；Redis leader/wake/取消 hint 不能创造或完成业务事实 | hint 丢失走 PG 慢兜底；hint 冲突由 PG claim/lease 仲裁 | 多副本/故障测试 S-07/E-04 |
| INV-08 | 同一草稿的测试执行互斥；console 写回 revision CAS 唯一决定成功 | 冲突 `DRAFT_TEST_BUSY` 或 revision 冲突；Console PG 占用 release compare-token/按 expires_at 到期回收；PG 不可用 fail-closed；不使用 Redis draft lease | S-08/E-03 |
| INV-09 | 维护循环同时最多一个 leader；失约后旧 leader 不再执行破坏性清理 | Redis 比较 token 续租；旧 leader 每批检查租约或直接停止；清理本身幂等/有界 | S-07/E-04 |
| INV-10 | 无 PG↔Redis 双写/双读；PG 模型 live 表删除后旧代码不能运行 | 发布排空、备份、迁移版本检查；混跑旧 Pod 直接 readiness/迁移检查失败 | S-06/B-04 |

### 3.5 数据设计

#### Redis key 布局（`muad_contracts.model_control`）

命名根：`muad:modelctl:{{{tenant_id}}}:...`（`{tenant_id}` 是字面 hash tag；所有函数由 contracts 生成，禁止调用方拼 key）。同一租户模型控制 key 同 slot；key 目录与大小边界如下（字段均为紧凑整数/字符串，版本前缀 `v1`）：

| Key 模式 | 类型 | 内容/用途 | 生命周期/边界 |
|---|---|---|---|
| `muad:modelctl:{tenant}:meta` | Hash | `gen`、`server_run_id`、`control_state`（READY/AUTO_RECOVERING）、`recovery_id`/`recovery_started_ms`、`initialized_at_ms`、`schema` | 持久无 TTL；缺失/`run_id` 不符/schema 不符→写 run_id、`gen+1`、`control_state=AUTO_RECOVERING` 并返回可重试 `CONTROL_RECOVERING`；leader 持 PG 恢复栅栏读取一致证据快照后分批种子并原子切 READY；不等待 lease TTL 清空，不自动放行；旧 gen 有界清理 |
| `...:cap:KEY:<key_resource_id>` | Hash | `inflight`, `req`, `tokens`, `win_start_ms`, `gen` | 按资源存在；**不设被动 TTL**（`volatile-lfu` 下避免活跃占用被淘汰，且避免长租约期间过期）；`win_start_ms` 按 2 桶保守窗口滚动；由 Lua/leader 维护在 `inflight=0` 且窗口过期后显式清理/重置 |
| `...:cap:GROUP:<quota_group_id>` | Hash | 同上（额度组维度；共享组跨模型同 slot） | 同上 |
| `...:dispatch:<model_id>:<policy_hash>` | Hash | 每成员字段 `d:<deployment_id>:epoch/count/last_picked_ms` | 按冻结策略版本；不设被动 TTL；**dispatch 统计是可重建调度统计，不持久化进 PG evidence，重建时允许重置/重新初始化**，不要求恢复历史次数；leader 维护清理空闲/旧策略 |
| `...:lease:<call_attempt_id>` | Hash | state/epoch/owner/owner_type/owner_id/workload、reservation_id、deployment/credential/credential_revision/key_resource/quota_group、reserved_tokens、issued_ms/lease_until_ms/deadline_ms、Task actor/execution、`gen`；SETTLED 紧凑字段（state/epoch/reservation_id/outcome/released/settled_at_ms、deadline_ms、retention_until_ms） | ACTIVE/UNKNOWN/SETTLED 持久无 TTL；UNKNOWN 受上限；SETTLED 保留至 `max(settled_at+最小保留期, deadline_ms+结算宽限)` 由 `settled:index` 清理；保留期内幂等，清理后显式 `MODEL_CALL_LEASE_LOST`；原 deadline 不可延长，超原期限不得再预占；恢复仅在初始 PG lease_until 仍有效时重建 ACTIVE，过期/未知保守 UNKNOWN |
| `...:settled:index` | ZSet | member=`call_attempt_id`，score=`retention_until_ms = max(settled_at_ms + model_control_tombstone_min_retention_ms, deadline_ms + model_control_settlement_grace_ms)` | leader 每批取 score <= now 且仍 SETTLED/gen 匹配成员，删除 lease/reservation/关联索引；不设被动 TTL；清理幂等有界；replay 期内重建 tombstone/reservation 映射（不计容量） |
| `...:reservation:<reservation_id>` | Hash/紧凑编码 String | **最小 routing identity**：`call_attempt_id`、owner_type/owner_id（含 Task actor/execution）、workload、deployment_id、key_resource_id、quota_group_id、credential_id、路由校验所需最小字段 | reserve Lua 原子写入并与 lease 生命周期同步；**API-17/29 renew/settle 先读取此映射一次构造显式 KEYS 再调用一次主要 Lua（总 ≤2 Redis RTT）**；脚本仍校验真实 lease epoch/owner/actor/state，不信任映射替代 lease；SETTLED 保留至 retention 清理；UNKNOWN 保留直至证据/管理结算；不设被动 TTL；恢复从 evidence 重建 |
| `...:active:expiry` | ZSet | member=`attempt_id`, score=`lease_until_ms`（只含 ACTIVE） | 每次 reserve/renew 更新；settle/mark_unknown 移除；清扫 `ZRANGEBYSCORE -inf now` 有界批处理 |
| `...:workload:<deployment_id>:<workload>` | ZSet | member=`attempt_id`, score=`lease_until_ms`（ACTIVE 在飞） | 供背景份额/老化判定；ZCOUNT(score>now)；结算/清扫移除 |
| `...:live:cred:<credential_id>` | Set | ACTIVE+UNKNOWN attempt_id 集合（供 Console `has_live_leases`：`SCARD>0`；成员去重） | reserve 加入；settle 移除；清扫 ACTIVE→UNKNOWN 仍保留；跨租户隔离在 key tag；Redis 不可用 Console 变更拒绝 |
| `...:live:group:<quota_group_id>` | Set | 同上（无组 Key 不建） | 同上 |
| `无`（Draft Shell） | — | **取消 Redis draft-lease key**；Draft 测试互斥/删除权威改为 Console `control.skill_draft` 行短事务占用（§3.5/§3.6），不依赖 Redis 失权/淘汰/TTL | — |
| `...:unknown:index` | ZSet | member=`attempt_id`, score=进入 UNKNOWN 时间 | UNKNOWN 积压监控/上限/管理核对；SWEEP 有界轮转批次按时间/游标扫描与本批过期 ACTIVE 合并对账（无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG；未完成 UNKNOWN 不重复 UPDATE）；有 PG 终态证据才幂等内部对账释放，不按年龄释放；settle/管理/对账移除；上限 `model_control_max_unknown` 超限拒绝新 reserve 告警（保留占用不自动清零）；API-30 先授权审计+绑定 action_id；恢复按证据重建上限/索引 |
| `...:leader:<loop-name>:<scope>` | String | leader owner token（含模型控制自动恢复每租户/槽 leader） | SET NX PX + Lua renew compare-owner + release compare-delete；TTL 按循环节拍；重建 leader 失约后下一 leader 幂等重做 |
| `muad:task:wakeup` / runtime wake channel 等 Pub/Sub channel | Pub/Sub（无持久化） | 轻量唤醒 hint（class/可选 run/task id；只作提示；复用现有 worker wakeup 与 EventTailHub 模式），辅以进程内 event | PG commit 后 publish；不建持久 token 队列/BRPOP 总线；订阅失败/丢失由有界慢轮询兜底；不得用 hint 决定状态/权限/是否执行 |
| `...:hint`/取消索引 | Pub/Sub 或短 TTL key | 既有 EventTailHub 唤醒/取消提示；按批合并发布 | 仅提示；PG fallback |

> 键布局由 contracts 提供构造函数并单测 CRC16 slot 全部相同；所有脚本 key 显式传 `KEYS`；生产实测为 Redis 6.2.20 Cluster（4M2R、`volatile-lfu`、无 AOF、配置不可改）。所有**正确性关键 key 不设被动 TTL**，只由 Lua 在安全时机主动清理/重置（旧代际按 `gen` 隔离并清理）；`meta.server_run_id` + `INFO server/run_id` 检测重启/切主/slot 迁移/控制态丢失并触发 `AUTO_RECOVERING` 证据自动重建（非 TTL 清空、非人工 reset）；不做全局 `WAIT`；OOM/READONLY/CLUSTERDOWN/超时按 fail-closed 映射。

#### Lua 脚本契约（Runtime `infrastructure/model_control_lua.py`）

所有脚本通过 `EVALSHA`（首次 `SCRIPT LOAD` 发往全部 master，`EVAL` 回退）执行；**所有访问 key 由 contracts 生成并显式放入 `KEYS`，客户端校验全部同 slot 后路由，脚本内禁止动态拼 key**；时间一律取脚本内 `redis.call('TIME')`（Redis 6.2.20 已实测 plain `TIME`+写可用），不使用客户端墙钟。每个写/租约脚本开头读取 `redis.call('INFO', 'server')` 提取 `run_id`，与 `meta.server_run_id` 比较；若 `meta` 缺失、`run_id` 不一致或 schema 不符，则写当前 `run_id`、`gen+1`、`control_state=AUTO_RECOVERING`、记录 recovery 标记并返回 `CONTROL_RECOVERING`（可重试）；leader 以 PG 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 事务结束并读取一致证据快照后，分批重建容量/窗口/ACTIVE（仅初始 PG lease_until 有效）/UNKNOWN/replay 期 SETTLED（compact tombstone/reservation 映射，不计容量），`REBUILD_FINISH` 原子切 `READY`；重建期间旧/新调用 fail-closed 可重试（READY 后恢复的 ACTIVE 可续租/结算，已过期按 UNKNOWN 保留），不通过 lease TTL 清空、不需要人工 reset。脚本返回封闭状态表，Python 侧映射既有 `AppError`/DTO，不把 Lua 原始错误直接暴露给用户。`INFO server` 只取 server section，已确认 ACL 允许 `+info`。

| 脚本 | 输入（KEYS/ARGV 摘要） | 原子行为 | 错误/返回 |
|---|---|---|---|
| `RESERVE` | **KEYS 显式**：meta、所有候选 cap KEY/GROUP/dispatch/workload keys、lease/active/live/reservation/settled/unknown keys（contracts 生成同 slot，禁止脚本派生）；ARGV：attempt_id/reservation_id、owner/owner_type/owner_id、task actor/execution、workload、model_id/policy_hash、候选配置、reserved_tokens/deadline_ms/lease_ttl_ms/wait_since_ms/candidate_count | 校验 `INFO server run_id` 与 meta：非 READY→`CONTROL_RECOVERING`（不写容量/lease）；若同 attempt 已存在：校验冻结身份、**不得改写/延长原 deadline**，若 now 超过原 deadline 或试图提交更晚 deadline 拒 `MODEL_WAIT_TIMEOUT`/`MODEL_CALL_LEASE_LOST`（同一 attempt 续期不允许）；否则校验候选可执行/容量窗口/工作负载份额，选最小，原子写 dispatch/capacity/lease=ACTIVE/reservation routing 映射/active/workload/live；不执行 WAIT | `OK`、`REUSED`、`MODEL_CAPACITY_UNAVAILABLE`、`MODEL_DISABLED`、`CREDENTIAL_MISSING`、`MODEL_CALL_LEASE_LOST`、`MODEL_WAIT_TIMEOUT`、`CONTROL_RECOVERING`、`CONTROL_UNAVAILABLE` |
| `RENEW` | **KEYS 显式**：meta、lease、active expiry/workload 等（内部 allocation 上下文直接构造；API-29 用 reservation 映射构造）；ARGV：attempt_id、epoch、owner/actor | 校验 `INFO server run_id`/meta；AUTO_RECOVERING→`CONTROL_RECOVERING`；READY 后仅 ACTIVE 且 epoch/owner/actor 匹配且未过期；只前进 lease_until_ms 不超过 deadline_ms；更新 active/workload score；**不触碰 PG evidence（renew 零 PG IO；PG 中的 lease_until 仅是 reserve 初始租约，不作为续租来源）**；支持恢复后由初始 lease 有效的 ACTIVE 续租；本地不可达/超安全期限停手 | 成功 lease；`MODEL_CALL_LEASE_LOST`、`CONTROL_RECOVERING` |
| `SETTLE` | KEYS 显式：meta、reservation/lease、cap KEY/GROUP、active expiry/workload/live/unknown/settled 索引（由 routing/内部上下文组合）；ARGV attempt/reservation/epoch/owner/actor/outcome/usage/proof/lease_ttl；受信内部证据对账带 `trusted_evidence`（公共 API 不可设置） | **调用前 PG 证据终态事务已按 PG-27 校验并提交**（或受信内部证据对账的 PG 终态证据）；校验 run_id/meta；定位并校验 lease epoch/owner/actor/state；按 §3.4 幂等/单调，**Redis 释放严格使用 PG 已提交的 outcome/usage**（不采用与 PG 不同的调用方结果）；NOT_SENT 释放窗口请求/token；SUCCEEDED/FAILED 按已提交 usage 保守替换；更新/移除索引；SETTLED 持久紧凑 tombstone+settled:index（retention_until 公式）；UNKNOWN 保留容量；公共 API 拒 UNKNOWN+NOT_SENT；仅受信内部证据对账可按 PG 终态证据（含 NOT_SENT）结算；不释放新代际容量 | `{state,released}`、`MODEL_CALL_OUTCOME_UNKNOWN`、`MODEL_CALL_LEASE_LOST`、`CONTROL_RECOVERING` |
| `SWEEP_EXPIRED` | KEYS 显式：meta、active expiry/lease/unknown:index/unknown/live/workload/reservation/cap/settled keys（按批构造同 slot KEYS）；租户枚举 leader PG 控制配置 distinct tenant_id+有界游标 | leader-only **批处理**：1) 取过期 ACTIVE 批次；2) 从 `unknown:index` 取有界轮转 UNKNOWN 批次（游标/score 轮转，避免长期未知项饿死其他项）；合并 ids（本批无过期 ACTIVE 且无待核对 UNKNOWN（无候选）时不查 PG）；3) 批量读 lease/routing；4) 按 PK `id=ANY(ids)` 一条/有界批查询 PG evidence；5) 有终态 SETTLED 证据→按 PG 已提交 outcome/usage 幂等内部对账释放（NOT_SENT 仅内部受信证据，单调）；无终态→保守保留（ACTIVE 过期则 PG-first 标 UNKNOWN 后 Redis mark UNKNOWN；已在 UNKNOWN 的不重复 UPDATE）；6) 同步清理 settled:index 到期 tombstone/reservation/旧 gen；evidence 清理必须在必要对账后且 Redis 无待释放 ACTIVE/UNKNOWN、Redis 可用时执行；AUTO_RECOVERING 跳过；不逐 attempt 网络/PG 调用；不按 UNKNOWN 年龄释放；**若过期 ACTIVE 按 PK 查无 PG evidence（RESERVE 成功但 PG 回滚/崩溃）→不直接释放/不标 UNKNOWN：触发既有租户恢复流程（置 AUTO_RECOVERING；leader 经 READ COMMITTED 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 事务结束并重查；仍无证据=未提交绝不允许派发→重建排除该预占/释放容量；PG 查询失败/事务未结束/证据存在含 UNKNOWN 不直接释放）** | 批次计数/失败可观测；不释放未确认容量；不重复更新未完成 UNKNOWN；清理幂等有界 |
| `REBUILD_BEGIN` / `REBUILD_SEED` / `REBUILD_FINISH` | KEYS 显式：meta、租户控制 key、leader/recovery key；ARGV recovery_id/gen/seed 数据（批量 attempts 的索引条目） | 所有恢复 Lua 在脚本内原子校验实际 leader owner + gen/recovery_id；`REBUILD_BEGIN` 置 AUTO_RECOVERING；先**栅栏短事务**按固定顺序配置行 `FOR UPDATE` 等待在途 reserve 结束并释放配置锁；AUTO_RECOVERING 阻止新 reserve 提交证据；再另开 **READ COMMITTED 读取事务**执行单条 `UNION ALL` 用服务端游标按同一语句快照分批读取（open ACTIVE/UNKNOWN UNION ALL SETTLED retention_until>now；非 REPEATABLE READ/同语句 CTE；禁止固定时间多次分页 SQL），逐批构造种子并 `REBUILD_SEED`（仅初始 lease_until>now 恢复 ACTIVE、过期 UNKNOWN 且 PG evidence 标 UNKNOWN 先于 Redis、窗口计数、replay-only 紧凑 tombstone/reservation 不计容量、dispatch 重置）；容量按资源聚合后以绝对值 HSET 写入（attempt 种子同值幂等），客户端/网络重试不重复累加；`REBUILD_FINISH` 确认本轮种子全部完成才原子切 READY；无额外 issued_at 索引；栅栏后重查仍无 PG evidence 的旧预占排除/不种子并释放容量；PG 查询失败/事务未结束不 READY、不释放 | 计数/错误；CONTROL_RECOVERING；旧 recovery_id/leader 拒绝 |
| `LEADER_ACQUIRE/RENEW/RELEASE` | **KEYS 显式**：leader key；ARGV owner/ttl/now | SET NX PX / compare-owner 续租/释放；包含每租户模型自动恢复 leader | token/失败 |

- `reserve` Python 编排：开始短 PG 事务对容量相关配置行 `FOR SHARE`（合并候选/限制/Task 归属/actor 校验）；调 `RESERVE` Lua（显式 KEYS；`INFO server/run_id`/READY 守卫、容量/dispatch/lease/reservation 映射/索引原子写）；**同一 PG 短事务插入精简 `model_call_evidence` 并 COMMIT 后才返回 allocation/允许发送上游**；证据写失败→`release_unsent` Lua 并显式报错（绝不发上游）；不执行 WAIT；随后 API-09 凭据解析/version 校验不一致则释放未发送重选。**恢复栅栏**依赖所有 reserve 在返回 allocation 前都持配置 `FOR SHARE` 到证据提交：leader 的 `FOR UPDATE` 等待这些事务全部结束，因此不会漏掉 Redis RESERVE 成功但证据尚未提交的在途调用；证据未提交则调用方拿不到 allocation/绝不发上游。
- `renew`/`settle` Python 编排：**renew 只读 Redis**（显式 KEYS；内部 allocation context 1 次主要 Lua；API-17/29 先读 reservation routing 1 次再 Lua，≤2 Redis RTT），不写 PG evidence，AUTO_RECOVERING 可重试/失约本地按安全期限停手。**settle 顺序与 PG 合法性校验（PG-16/27/28）**：结果确定后先在 PG 短事务按 tenant/attempt/owner/actor/epoch/state/证据合法性条件 `UPDATE ... RETURNING` 更新 evidence 终态/outcome/usage/retention_until 并与模型审计/完成事实同事务（session-aware；主事务持锁不调用 AuditBatcher）；SUCCEEDED/FAILED 需完成证据，NOT_SENT 仅 state=ACTIVE+可信未派发证据，PG/Redis UNKNOWN 禁止被陈旧 ACTIVE 覆盖（sweep/mark/恢复先 PG UNKNOWN 再 Redis），相同结果幂等、矛盾结果拒绝且 PG 不改；COMMIT 后才调 Redis `SETTLE` 且严格按 PG 已提交 outcome/usage；PG 失败保守保留，Redis 失败 caller 重试/崩溃后 SWEEP 对账；管理结算顺序为 Console 授权审计 COMMIT→Runtime PG 证据终态 COMMIT→Redis SETTLE→Console 结果审计，action_id 绑定内容不一致拒绝。
- 只读排空：Console/调用方通过 `has_live_for_credential/group` 直接 `SCARD/EXISTS` live 索引并校验 `meta.server_run_id` 存在/匹配且 `control_state=READY`；Redis 不可用/控制态缺失/`AUTO_RECOVERING`→fail-closed 错误不返回 false；旧 PG `model_call_lease` 查询删除；仅在既有 `requires_drain` 规则成立时执行排空校验；行锁覆盖所有影响 reserve 的配置变更但不扩大排空阻塞。
- 清扫/leader：`SWEEP_EXPIRED` 由 leader-only 批量执行（每批检查 leader lease）：过期 ACTIVE 批次 + `unknown:index` 有界轮转 UNKNOWN 批次合并 ids（无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG）；批量读 lease/routing、按 PK 批量查 PG evidence；有终态 SETTLED 证据按已提交 outcome/usage 幂等内部对账释放（NOT_SENT 仅受信内部证据），无终态保守保留（ACTIVE 过期则 PG-first 标 UNKNOWN 后 Redis mark；未完成 UNKNOWN 不重复 UPDATE、不按年龄释放）；**过期 ACTIVE 查无 PG evidence（RESERVE 成功但 PG 事务回滚/进程崩溃、Redis 健康不触发重建）时不得直接释放/标 UNKNOWN，而是触发既有租户恢复流程：置 AUTO_RECOVERING，由 leader 用同一 READ COMMITTED 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 事务结束并重查；栅栏后仍无证据（未提交证据绝不允许返回 allocation/发上游）则在重建中排除该预占并释放容量；PG 查询失败、事务尚未结束、证据存在（含真实 UNKNOWN）均不直接释放**；evidence 清理必须在必要对账后且 Redis 无待释放占用/可用时执行；同步清理 settled:index/旧 gen/终态证据；租户枚举 PG 控制配置 distinct tenant_id+有界游标；不逐 attempt 网络调用；UNKNOWN 管理 API-30 先授权审计。
- **自动重建 leader**：Lua 检测控制态异常置 `AUTO_RECOVERING`；每租户/槽 leader 持重建租约（全部恢复 Lua 原子校验 leader owner/gen/recovery_id）；先开**栅栏短事务**按固定顺序配置行 `FOR UPDATE` 等待在途 reserve 结束（reserve 持 FOR SHARE 到证据 commit；证据未提交不会返回 allocation/发上游）后释放配置锁；AUTO_RECOVERING 阻止新 reserve 证据；另开 **READ COMMITTED 读取事务**执行单条 `UNION ALL`（open ACTIVE/UNKNOWN UNION ALL SETTLED AND retention_until > recovery_time）并用服务端游标按同一语句快照流式读取（禁止固定时间多次分页 SQL；非 REPEATABLE READ/同语句 CTE；复用 open/settled_retention 两 partial index；游标连接占用/时长计量）；AUTO_RECOVERING 下逐批 `REBUILD_SEED`（attempt 种子同值幂等；容量按资源聚合后绝对值 HSET，不依赖重试保护）：仅初始 PG lease_until>now 的 ACTIVE 恢复原 identity（续租后初始过期保守 UNKNOWN 保留容量，不承诺续期），过期/未知 UNKNOWN（PG evidence state UNKNOWN 先于 Redis），窗口按已提交证据 usage/保守预留聚合，replay-only 只恢复紧凑 tombstone/reservation 映射，dispatch 重置；栅栏后重查仍无 PG evidence 的旧预占（未提交证据绝不允许返回 allocation/发上游）不种子 Redis 并在新代际排除/释放容量（由 SWEEP 缺失证据触发或重建发现）；PG 查询失败/在途事务未结束不释放不 READY；完成后 REBUILD_FINISH 原子 READY；失败/leader 失约幂等重做；无 TTL 清空/无人工 reset。

#### 主动清理、保留量上限与恢复加固（v0.8/v0.9）

**容量口径、拓扑与最终态**

- 并发口径按**500 执行槽位**设计（Runtime + Worker 总执行槽位；未来增加 Runtime 副本时按总槽位线性扩展）。生产 Redis 拓扑、配置以最新生产只读探针 `build/REDIS-ENVIRONMENT.md` 为唯一事实源：6.2.20 Cluster **4 master + 2 replica**（6 节点 2C/4G/50GB NVMe；208/211 无 replica；每 master `maxmemory=2,791,000,000` ≈2.6GiB，`volatile-lfu`、无 AOF；v0.8 初稿误写 3M3R，已按探针纠正）；replica 只复制数据、不增加单 slot 容量，单租户 `muad:modelctl:{tenant}:*` 落同一 hash slot/master。
- 最终态/清理语义保持不变：`ACTIVE`/`UNKNOWN`/`SETTLED` 均无被动 TTL；`SETTLED` tombstone 的 `lease` + `reservation` 保留到 `retention_until = max(settled_at+最小保留期, deadline_ms+结算宽限)`，到期后清理删除 `lease`/`reservation` 并 `ZREM settled:index`；`UNKNOWN` 不按年龄释放，受既有 `model_control_max_unknown` 上限约束，经管理/受信证据结算后再清理；PG `model_call_evidence` 按同一 retention 清理；重建仍按 `clear_control_state_for_rebuild` 清理除 `meta`/leader 外控制 key。不做被动 TTL、Run 终态提前删除、每调用 `INFO memory` 检查、新定时器或新后台任务。
- **500,000 只是候选默认值，不是已验证的内存安全保证**：实际内存必须把 key 名/tenant 长度、lease hash 与 reservation JSON 实际编码、三个 ZSET 维护成本、常驻 dispatch/cap、碎片、同 master 其他业务数据和恢复峰值都纳入实测校准。500 槽位纯模型估算 122/s × 3900s ≈ 475,800 条，距离 500,000 仅约 5% 余量；持续高负载/更长 deadline 可能触发正常拒绝，TASK-019 必须用 1 万/10 万/50 万 SETTLED 与混合状态实测后校准上限/清理吞吐。`model_control_max_retained_attempts` 只提供**单租户 attempt 数量硬上限**；单 master 总内存还取决于实测预算和共享负载（多租户共用 master 的 master 级保护不在本任务）。

**到期筛选与空闲零 PG IO（P1-02）**

- `settled:index` 到期筛选必须使用 Redis 服务端 `TIME` 按 score 筛选（Lua / `ZRANGEBYSCORE settled:index -inf now LIMIT 0 batch_size`），只返回到期 attempt 身份；不得用 `ZRANGE key 0 limit-1` 取最早成员再过滤。
- 无到期成员时：不读取 lease/reservation、不触发正常 PG 清理、不读取 evidence；仅有未到期 tombstone 不产生额外清理负担；不依赖客户端时钟；`SweepReport.evidence_queried` 必须与实际 PG 查询一致。
- 过期 ACTIVE + `unknown:index` 轮转对账每轮最多一次（`limit` 语义不变），与 tombstone/evidence 主动清理循环分离；每个清理批次不得重复读取待对账项。

**主动清理顺序、确定性 reservation 与 IO 收敛（P1-01/P1-03）**

- 正常清理每批固定为 **PG-first、Redis Lua 最终校验清理**：
  1. Redis 服务端时间筛出到期 `SETTLED` attempt（只返回到期身份，不做全量 HGETALL）。
  2. PG 按同一 `(tenant_id, attempt_ids)` 条件批量 `DELETE ... WHERE state='SETTLED' AND retention_until <= statement_timestamp() ... RETURNING`；正常路径只对返回行继续，PG 异常/失败立即停止本轮、不清理 Redis tombstone；对未命中的少量身份（不含已删除成功行）用**一次批量 SELECT** 分类，禁止逐 attempt 查询：记录不存在（前轮已删除）允许继续 Redis 清理；仍为 ACTIVE/UNKNOWN 或 retention_until 尚未到期不允许清理 Redis；PG 查询异常不允许清理。禁止把 DELETE 返回 0 行无条件视为幂等成功。
  3. Redis Lua 以显式 KEYS 再次校验 `state=SETTLED`、`retention_until <= Redis TIME`、generation/recovery 身份与确定性 reservation ID 匹配，原子删除 `lease`、`reservation` 并 `ZREM settled:index`；Redis 失败则到期记录保留并在下一轮重试（PG DELETE 幂等）。不允许 Redis 清理成功后 PG 删除失败导致 evidence 永久残留。
- 保留**低频独立 PG 兜底清理**：复用既有维护循环做节流低频检查（不每 tick/每清理批次查询、不新增后台任务），覆盖 Redis 重建/状态丢失/异常后已无 tombstone 的历史过期 evidence；正常无到期 tombstone 的 sweep 仍不得触发正常 PG 清理。
- 将确定性 reservation ID 构造收敛到 contracts：`uuid5(NAMESPACE_URL, f"muad:model-reservation:{tenant_id}:{call_attempt_id}")` 成为正常 reserve/恢复种子/清理共用的唯一构造函数；恢复记录必须验证满足同一确定性契约（不满足则显式失败，不采用计算 key 优化）。清理通过 contracts 直接得到 reservation key，只按需读取最小状态字段，避免重复完整 HGETALL lease/reservation、PG 删除前重复读和逐 attempt 网络往返。

**批次、吞吐与保留量硬上限（P1-04/P1-05）**

- 每批 `MAX_BATCH_CLEANUP=128`、每 tick 最多 64 批只是初始校准候选；实际周期 = sweep 间隔 + 本轮清理耗时 + 其他租户处理耗时，不能把 `64×128/30s≈273/s` 当保证。TASK-019 用 127/128/129、8,192/8,193（单轮预算边界）、受保护 ACTIVE/UNKNOWN 混入 PG 到期候选、持续 50/s 与 122/s 到期流量、快速失败风暴触发上限等测试/压测校准批次数/节拍/上限；优先不加新配置或调度器，按真实结果调整现有参数。
- `SharedSettings.model_control_max_retained_attempts`（候选默认 500,000，实测后确定）在 `RESERVE` 创建新 lease/reservation 前由现有 Lua 原子检查 `ZCARD(settled:index)+ZCARD(active)+ZCARD(unknown:index) >= 上限`；超限返回可重试 `MODEL_CAPACITY_UNAVAILABLE`（reason `CONTROL_BACKLOG`，不新增对外错误码）；不增加正常 RESERVE Redis RTT。只有身份一致、原 deadline 有效、**当前 `lease_until` 仍有效**且 state=ACTIVE 的同 attempt 才允许幂等 REUSE，且不受上限拦截；已有 ACTIVE 仍可 `RENEW`/`SETTLE`；清理释放后自动恢复预占；既有 `model_control_max_unknown` 上限独立生效。

**恢复规模与 leader 围栏（P0-01）**

- 恢复栅栏与一致快照（v0.11 修订，替代前文任何“在配置锁事务内完成全部读取”的表述）：`REBUILD_BEGIN` 先置 `AUTO_RECOVERING`；恢复 leader **短事务**按固定顺序对配置行 `FOR UPDATE` 等待所有持 `FOR SHARE` 在途 reserve 提交/回滚后即提交释放配置锁（在途 reserve 要么证据已提交并被可见，要么未提交且无 allocation/不发上游）；AUTO_RECOVERING 期间新 reserve 在 RESERVE Lua 侧 fail-closed，不产生新证据。随后恢复 leader 另开 **READ COMMITTED 读取事务**，执行**单条 `UNION ALL`** 查询（A open ACTIVE/UNKNOWN；B SETTLED AND retention_until > 该语句 recovery_time；复用两 partial index）建立**同一语句快照**，用 PostgreSQL 服务端游标逐批读取，禁止“固定 recovery_time + 多次独立 keyset/paginated SQL”（READ COMMITTED 多语句会混入状态变化）；游标事务持有单条 PG 连接直到读取与种子写入完成，必须量化连接占用/时长；读取快照之后提交的结算（如 ACTIVE→SETTLED、UNKNOWN→SETTLED）以 PG 证据为准，由既有 SWEEP/对账在 READY 后幂等收敛，不混入同一 attempt 的重复容量/索引。
- 恢复一致性与内存有界：不得在恢复期间同时持有全量 Redis key 列表、全量 evidence 行和全量 seeds；逐批将游标行构造为种子并写入，只保留当前批与容量聚合（资源数有界）；每批续租并校验恢复身份，失权立即停止，旧 leader 不再删除/写入；不新增持久批次去重表。
- **恢复容量绝对值幂等写入（TASK19-R04）**：容量/window 聚合（per key_cap/group_cap 的 inflight/req/tokens/win_start_ms）在整个恢复期间累计，按资源使用**绝对值 HSET** 写入（可在读取完成后一次或每批以当前累计绝对值写入，禁止 `REBUILD_SEED` 使用 `HINCRBY` 增量）；AUTO_RECOVERING 期间无正常预占，绝对值写入在 redis-py 内部重试/同一 Lua 重复执行时结果一致。attempt 种子写入（DEL+HSET lease、SET reservation、ZADD/SADD 索引）同样为同值幂等写入；`REBUILD_FINISH` 必须确认全部 attempt 种子与最终容量写入完成才原子 READY。保留同一 Lua 内实际 leader owner + gen/recovery_id 校验；不修改全局 Redis 客户端 retry 配置、不增加客户端管理或批次 marker。
- **恢复读取事务与 UNKNOWN 更新事务分离（TASK19-R05）**：恢复读取事务只执行单条 `UNION ALL` + 服务端游标，不执行任何 UPDATE、不在读取中途提交；若某批包含初始 lease_until 已过期的 ACTIVE，另开**条件更新短事务**（仅此异常分支需要第二条连接，压测记录连接需求避免池自等待）以 `WHERE state='ACTIVE' AND id=ANY(...) RETURNING` 批量标 UNKNOWN 并 **COMMIT** 后才构造/写 Redis UNKNOWN 种子（保持 PG-first）；若部分过期 ACTIVE 未被条件更新命中（可能已被真实结算抢先更新），在同一短事务内一次批量 SELECT 核实最新状态：SETTLED 按终态/replay 语义处理、不再写 UNKNOWN，缺失则不种子，禁止用陈旧快照覆盖已提交终态；无过期 ACTIVE 的批次不产生额外事务/查询。游标读取事务在游标耗尽后结束。
- 所有破坏性恢复 Lua（`REBUILD_BEGIN`、stale 清理批次、`REBUILD_SEED`/容量写入、`REBUILD_FINISH`）必须在**同一个 Lua 调用内**校验实际 leader owner 与 gen/recovery_id（显式 KEYS）；Python 层提前续租不能替代脚本内检查；`clear_control_state_for_rebuild` 用有界 SCAN 分批删除，每批受围栏 Lua 校验当前 recovery_id/gen/leader，失权/换代立即停止。
- 测试必须覆盖：第一批 ACTIVE 读取后真实结算、UNKNOWN 恢复中变 SETTLED、同一 attempt 不漏算/不重复计入容量、最终 active/settled/unknown 三索引互斥且容量与有效占用一致；同一 SEED 批次在客户端内部重复执行两次/响应丢失重试，最终容量、窗口计数及索引与执行一次完全一致；leader 校验成功但调用前失权时旧 Lua 不得写入；过期 ACTIVE 条件更新未命中时核实最新终态不覆盖；接近保留上限（10k/100k/500k 校准值）测量峰值 RSS、恢复耗时、PG 配置锁持有时间、游标连接占用、异常分支第二条连接需求与恢复期间 leader 切换/失权结果。不得只按 Redis 存储能力设定 50 万上限。

**正确性与 evidence 正常路径收口（CODE-R01/R02/R03）**

- **续租后重放（R01）**：PG 证据冻结初始 `issued_at`/`lease_until` 仅作初始事实，不因 renew 更新；同 attempt RESERVE 重放只校验稳定身份（tenant/attempt/reservation/owner/actor/workload/model/deployment/credential/revision/key/group/epoch/原 deadline/有效状态），不得把 Redis 返回的实时 `lease_until` 与 PG 初始 `lease_until` 比较；实时租约有效性由 Redis 校验；重放返回同一 reservation 且不重复增加容量。
- **过期 ACTIVE 重放（R02）**：RESERVE 的 ACTIVE 重放必须同时校验身份、原 deadline 未过、`lease_until_ms > now`、state=ACTIVE；过期 lease 不得通过 REUSE 获得调用资格，返回 `MODEL_CALL_LEASE_LOST` 并交由既有 SWEEP 对账推进。
- **Evidence 正常路径（R03）**：reserve 改为 `INSERT ... ON CONFLICT DO NOTHING RETURNING`，仅冲突时读取原记录校验；finalize 改为条件 `UPDATE ... RETURNING`，仅无命中时读取原行分类幂等/缺失/身份错误/非法状态；数据库时间折入 SQL（保持 PG 服务端时钟）；正常路径 evidence 相关 SQL 从 6 条降到 2 条（含时间获取），保留 PG-first 身份/状态/合法性/矛盾拒绝语义。

**最终验证（P1-06/P2-02）**

- TASK-019 直接包含最终真实候选复测（无需新增 TASK-020、不修改历史基线）：用包含 TASK-016/TASK-019 的代码重新生成候选产物，性能门禁必须绑定**当前生产源码版本/源码摘要**（不能复用 TASK-018 旧候选或单 Run 通过即整体通过），缺失必测场景即失败；正常性能与故障恢复分别判定。必测场景清单：单 Run 195/193（总 IO/SQL/事务/WAL/延迟）、**1000×1**（wake 放大、后台 SQL、CPU、admission、first-delta）、50×50、400/600/800 容量、长 Draft、50/s 与 122/s 持续到期吞吐、10 万/50 万保留记录内存/恢复/leader 切换、Redis 6.2.20 Cluster 切主/不可用安全恢复。历史基线可继续作为基线，禁止旧候选结果冒充本轮验证。人工验收扩展现有 B-01（不新增场景大类），覆盖保留量上限、持续到期吞吐、清理中断恢复、大量 tombstone 重建与在线影响。
- **低成本确定性不变量测试**：reserve 正常新增 evidence 恰 1 条 INSERT；finalize 正常完成恰 1 条 UPDATE；renew 零 PG 查询；硬上限检查零新增 Redis RTT；未到期 tombstone 零正常 PG 清理查询；无业务变化零 wake hint；同一维护节拍内扫描次数有界。防止后续需求无意重新引入 IO/唤醒放大。

#### PG 数据变更

**删除（直接升级迁移，desc）**：`runtime.model_capacity`、`runtime.model_dispatch_state`、`runtime.model_call_lease`（及对应 ORM、store、测试夹具/旧 PG 查询）；`runtime.model_invocation_audit` 保留全部历史与新写入，不变。

**不新增窄租约表：Run/Task 续租保持 HOT（索引 + fillfactor）**

设计评估过 `runtime.run_lease` / `task.task_execution_lease` 窄表，结论是不采用（会拆分执行权事实源并改 25+ 处锁/读取路径，且并非最优）：生产 baseline 单 Run 心跳更新量很小，非 HOT 直接来自 `ix_run_record_running_lease_until(lease_until) WHERE status='RUNNING'` 与 `ix_task_execution_running_lease_until(lease_until) WHERE status='RUNNING'`。

- 保留 `run_record` / `task_execution` 现有 `lease_owner/lease_until/heartbeat_at/execution_epoch|lease_epoch` 字段、现有锁序和 25+ 处 `lock_run_source`/execution 身份校验；
- 将两个 partial index 替换为**不含 `lease_until`/`heartbeat_at`/`update_time`** 的运行态索引：`ix_run_record_running(id) WHERE status='RUNNING'`、`ix_task_execution_running(id) WHERE status='RUNNING'`（reaper/claim 以索引过滤 RUNNING 行后再比较 `lease_until`，当前并发数有界，EXPLAIN 验证）；旧 `ix_run_record_running_lease_until` / `ix_task_execution_running_lease_until` 删除；
- 两张表设置 `fillfactor=80`（`ALTER TABLE ... SET (fillfactor=80)`），保证 HOT 在页内有空间；用 `pg_stat_user_tables.n_tup_hot_upd / n_tup_upd` 验收；
- `RunRecord` 现有 `lease_owner/lease_until/heartbeat_at` 与 `ensure_execution`/事件批/权限校验完全不迁移、不改锁序；
- `TaskExecution.last_checkpoint_id` **停止更新并删除列**：`TaskCheckpointStore.persist` 不再 UPDATE 宽行，恢复/等待改按已有 `ix_task_execution_checkpoint_exec` 读 `(execution_id, checkpoint_no DESC)` 最新行；`_locked` 已持 TaskExecution 行锁，不需要对最新 checkpoint 再次 `FOR UPDATE`（减少一次锁查询）；
- 心跳 `renew_execution` / Worker `_renew_lease` 合并 `database_now` + 条件 UPDATE + `RETURNING`（取消/期限读取）为单条语句，减少往返并保持 PG 时钟口径。

**`runtime.model_call_evidence` 最小持久执行证据（自动恢复，不恢复旧三张 live 表）**

> 复用评估：现有 `model_invocation_audit` 只在 attempt 完成/失败后写入（无法恢复在途），缺 `call_attempt_id/reservation_id/key_resource_id/quota_group_id/workload/reserved_tokens/初始 lease_until/deadline` 等恢复字段；canonical `model.started/completed` 仅带 `model_audit_id`，Probe/Memory/Task 工作负载不一定有 canonical 事件，不能可靠重建跨资源在飞与 RPM/TPM 窗口。因此选择独立**最小执行证据表**（只存恢复必需字段，不恢复旧三表/不存 dispatch 历史/实时计数/续租历史），其 INSERT/终态 UPDATE/清理周期 WAL/索引体积/HOT 由性能门禁完整测量；最终完成证据优先与既有模型审计/完成事务合并（PG-19/PG-22）。

| 项 | 方案 |
|---|---|
| 结构/字段 | `runtime.model_call_evidence`（StandardColumnsMixin，**PK `id` = call_attempt_id**；不建重复的 attempt/reservation 唯一索引）：tenant_id，reservation_id，owner_type，owner_id（run/memory_job/task_execution/probe），**task_actor_user_id**（TASK 授权冻结），model_id，deployment_id，credential_id，credential_revision，key_resource_id，quota_group_id，workload，lease_owner，epoch，reserved_tokens，issued_at，**initial lease_until**，deadline_at，state（`ACTIVE` 非终态初始/`UNKNOWN` 未知非终态（sweep/mark 可批量标，未及时标时恢复按初始 lease_until 过期/未知保守解释）/`SETTLED` 终态不可逆），outcome（SETTLED 时 `NOT_SENT`/`SUCCEEDED`/`FAILED`/`ADMIN_SETTLED` 等），usage（input_tokens/output_tokens），settled_at，**retention_until**（SETTLED 时计算）；不保存 API Key、正文、dispatch 历史/policy 次数、实时计数或续租历史；`model_call_evidence` 不是旧 live 租约表，不承担选池/dispatch/实时容量职责 |
| 索引 | **最小恢复/清理索引**：PK `id`（按 attempt_id 直接读取/终态更新/证据对账批量 `id=ANY`）；`ix_model_call_evidence_open(tenant_id, id) WHERE state IN ('ACTIVE','UNKNOWN')` 用于租户恢复开放集合；`ix_model_call_evidence_settled_retention(tenant_id, retention_until, id) WHERE state = 'SETTLED'` 同时覆盖恢复时 replay/window SETTLED 与 leader 清理（同一索引双向查询：`retention_until > now` 恢复、`<= now` 清理）；**不建 lease_until 时间索引**（sweep 由 Redis 发起的过期 attempt ids 按 PK 批量核对，不需要扫 PG ACTIVE）；**不建覆盖全部状态的无效 partial index / 重复 reservation 唯一索引**；状态从 open 转 SETTLED 时只发生一次索引谓词切换（open 索引删除+settled retention 插入），其余终态字段更新尽量保持 HOT，测算 `n_tup_hot_upd` |
| 写入/完成顺序 | **PG-14/16/27**：reserve Lua 返回 lease 后、Python 返回 allocation/发上游前，在配置 `FOR SHARE` 同一短 PG 事务插入证据并 COMMIT；失败→release_unsent/拒绝、绝不发上游；同 attempt replay 校验不改写/延长原 deadline，超原 deadline 拒绝。**结果确定后 PG 短事务条件更新终态**：`UPDATE ... WHERE tenant/attempt/owner/actor/epoch/state/证据合法 RETURNING`（正常路径不新增额外 SELECT；无行/冲突时只在该错误路径分类）——SUCCEEDED/FAILED 需完成证据；NOT_SENT 仅 state=ACTIVE+可信未派发证据（PG/Redis UNKNOWN 不得被陈旧 ACTIVE 覆盖；sweep/mark/恢复先提交 PG UNKNOWN 再改 Redis）；相同结果幂等回放、不同结果/矛盾拒绝且 PG 不变；UNKNOWN→SETTLED 单调不可逆；evidence 终态与模型审计/完成边界事实同事务（session-aware；持锁主事务不调用 AuditBatcher），COMMIT 后才 Redis SETTLE 并严格使用已提交 outcome/usage；PG 失败保守保留；Redis SETTLE 失败 caller 重试/崩溃由 SWEEP 对账；PG commit ack 丢失同 attempt 幂等重试。renew 不写 PG 证据 |
| 自动恢复算法（READ COMMITTED 栅栏 + 两 PG 读取集合） | `run_id`/meta 异常→AUTO_RECOVERING；leader 持重建租约（脚本内原子校验 owner/gen/recovery_id）；先开**栅栏短事务**按全局固定顺序对租户所有影响 reserve 的配置行 `FOR UPDATE`，等待所有持 `FOR SHARE` 在途 reserve 短事务提交/回滚后即提交释放配置锁（在途 reserve 要么证据已提交并被可见，要么未提交且无 allocation/不发上游）；AUTO_RECOVERING 期间新 reserve 在 Lua 侧 fail-closed；随后另开 **READ COMMITTED 读取事务**执行**单条 `UNION ALL`**（非 REPEATABLE READ/不得与加锁同语句 CTE）读取两集合：A `state IN (ACTIVE,UNKNOWN)`；B `state=SETTLED AND retention_until > recovery_time`（recovery_time 为语句内 statement_timestamp），用服务端游标按同一语句快照分批流式读取（禁止固定时间+多次独立分页 SQL），复用 open/settled_retention 两 partial index、无额外 issued_at 索引；读取事务持有单条 PG 连接直到读取完成并测量占用；逻辑上 B 在内存区分窗口影响/仅重放；逐批构造/种子 Redis（attempt 种子同值幂等；容量按资源聚合后绝对值 HSET 写入）：inflight=ACTIVE+UNKNOWN；窗口 req/tokens 按保守 2 桶规则从 open+窗口内 SETTLED 聚合（NOT_SENT 不计）；B replay-only 只恢复紧凑 tombstone/reservation 映射不计容量；**仅 PG initial lease_until > recovery_time 的 ACTIVE 恢复 ACTIVE（可续租/结算）；过期但 deadline 未到的保守 UNKNOWN（不恢复已续租长调用/不承诺跨故障续期），PG evidence state 先标 UNKNOWN 后写 Redis、更新失败保持 AUTO_RECOVERING 不 READY**；无法证明远端结束保留占用，后续真实完成证据幂等结算；dispatch 重置；无 TTL 清空/无人工 reset；按批读/种子；失败/leader 失约幂等重做；**对栅栏后重查仍无 PG evidence 的旧预占（未提交证据绝不允许派发）排除/不种子并释放容量；PG 查询失败/事务未结束不直接释放** |
| 保留/清理 | 仅清理 `state=SETTLED`（含 NOT_SENT 释放）且 `retention_until <= now` **且已完成必要 PG→Redis 对账/无待释放 ACTIVE/UNKNOWN、Redis 可用** 的行（leader-only 有界批物理删除/归档）；清理在 SWEEP 对账之后执行，Redis 仍占用/不可用则跳过，禁止完成证据先于必要核对被删；`retention_until = max(settled_at+最小保留期, deadline_at+结算宽限)`，配置保证最小保留期覆盖最大配额窗口+合法重试期；窗口外/超原 deadline 不得复用 attempt id；ACTIVE/UNKNOWN 不可 TTL 清空；evidence 行/索引/TOAST 监控；不重复写 `model_invocation_audit` |

**Draft Shell 测试占用迁移（Console 权威 PG 短事务）**

- 删除 Redis `muad:workspace:{tenant}:draft-lease:*` 逻辑与 `RELEASE_DRAFT_LEASE`；`control.skill_draft` 增加专用可空测试占用字段（`test_lease_owner_token`、`test_execution_id`、`test_run_id`、`test_lease_until`），不参与 revision CAS、不改变草稿内容语义。
- **占用期限覆盖完整受保护链路的绝对操作期限**（PG-24）：DraftShellRunner 的获取归档、解包、Workspace 准备、命令执行、差异扫描、revision CAS 回写、资源释放都必须在占用有效期内完成；在 acquire 前统一计算整个操作的绝对 deadline（总预算）并写入 `test_lease_until = deadline + 安全裕量`，Runtime 在命令启动前检查剩余时间、把 sandbox timeout 收紧到剩余预算，超时/过期必须停止对应执行并禁止回写；不按单一 `shell timeout + 裕量` 低估准备/回写阶段，不新增高频 PG 续租。
- Console 内部 acquire 短事务：锁目标 `control.skill_draft` 行 `FOR UPDATE`（tenant/owner/agent/id 且 `is_deleted=false`）→ 校验无未过期占用（`test_lease_until > now()` 则 `DRAFT_TEST_BUSY`）→ 写 owner token/execution/run/expires_at → 同事务返回草稿归档/版本信息；执行 Shell 期间不持 PG 事务/连接。
- release 短事务：按 token/execution compare-then-clear（同草稿行锁，幂等）；过期占用由下次 acquire/delete/archive/维护按 PG `now()` 清理；崩溃不阻塞超过绝对期限+裕量。
- Console `delete_draft`/archive 短事务：`FOR UPDATE` 锁同一草稿行；若占用未过期→`DRAFT_TEST_BUSY`；否则执行原删除/归档；Runtime 不持或写 Console 表（经内部 HTTP）。
- 测试占用与 revision CAS/草稿删除共享同一行锁，关闭“fetch archive 与加锁之间被删”和 Redis 淘汰/跨服务权威问题；workspace 文件 lease 仍按 execution 独立 Runtime 短事务。

**`runtime.runtime_snapshot` 共享改造（已重新确认纳入，生产数据支持）**

**生产实测依据（2026-12-16）**：`runtime.runtime_snapshot` 39.7MB / 实际 1,649 行（`pg_stat_user_tables.n_live_tup` 因统计重置曾显示 1，不能作为行数依据）；仅 112 个不同 `content_hash`，重复行 1,537（**93.2%**），平均约 24KB/行（heap 1.8MB、index 0.24MB、**TOAST 37.1MB**）；Top hash 重复 130/94/83/82/79/67/56/53/44/43 次；直接估算可去掉重复行体积约 35.3MB，同时减少同量级的 INSERT/WAL/TOAST 写入。读放大是另一个独立问题：短窗 `runtime_snapshot_pkey` 仍扫描约 3.9k 次（每次整行含 TOAST），必须配合按需列读。

| 项 | 方案 |
|---|---|
| 结构 | 移除 `run_id` 列与 `uq_runtime_snapshot_run_id`；新增不可变内容唯一 `UNIQUE (tenant_id, content_hash) WHERE is_deleted=false`（`uq_runtime_snapshot_tenant_content_hash`）；保留 full columns（含 schema_version/agent_revision/model_revision/catalogs/policy/prompt_template_version）与 StandardColumns；`content_hash` canonical 覆盖全部列；不存密钥 |
| 写入 | `build_snapshot` 计算 canonical full-column `content_hash`；同一事务内 `INSERT ... ON CONFLICT (tenant_id, content_hash) WHERE is_deleted=false DO NOTHING RETURNING id`；未返回则按 `(tenant_id, content_hash)` 查询现有行（`FOR KEY SHARE` 并保持到引用提交）并**逐列校验**内容/hash 一致，不一致中止告警；`run_record.snapshot_id`、`run_continuation.snapshot_id`、`memory_consolidation_job.snapshot_id` 三类引用写入同事务持有快照行 `FOR KEY SHARE` 至提交；不按 Run 复制 JSONB |
| 读取 / 归属 | **所有旧 `snapshot.run_id` 依赖改成 `(run.tenant_id, run.snapshot_id)` 的显式归属/引用校验**，不再用 `snapshot.run_id == run.id`：`run_service._load_snapshot`/`_get_run_in`/`_build_executor`、`execution_checkpoint`（仅 `policy_json`）、`memory_job_enqueue`/`memory_jobs`/`memory_job_effects`/`memory_consolidation`/`memory_consolidation_effects`/`operations`/`materialization`/`finalization/maintenance`/`learning_case_runner`、`admin_run_repository`、Console `run_event_query_repository` JOIN、`dto.snapshot_summary`、`golden_set`、`learning_replay`；每处只 `select` 所需列（执行路径主要 `policy_json`/`agent_json`/必要 catalog，不加载整行 24KB TOAST）；读 `snapshot_id` 必须带 `tenant_id` 谓词，跨租户/缺失/软删显式报错，不能退化为空定义 |
| 保留 / 清理 | 共享行永不 UPDATE；保留清理 `FOR UPDATE SKIP LOCKED` 锁定候选超期共享行，在同一事务检查三类引用（`run_record/run_continuation/memory_consolidation_job.snapshot_id`，**含软删引用行保守计入**）均 `NOT EXISTS` 后**物理删除**（不软删，无残留行）；仍被任意引用则跳过；与引用创建竞争由行锁串行：创建持 `FOR KEY SHARE`（删等待），清理持 `FOR UPDATE`（创建等待并看到删后按 hash 重试/重建），不删仍被引用行；清理走 `(tenant_id, content_hash)`/引用列索引，leader-only 有界批；Spec Delta 将“随 Execution 释放”改为“最后引用释放” |
| 存量去重迁移 | 排空/备份后按 `(tenant_id, content_hash)` 分组预检逐列严格比较全部内容列（canonical JSON）不一致即中止告警；保留最早 `(create_time,id)` 规范行，重指向三类 snapshot_id 并校验行数，删除重复行（生产 1,649→112），删除 run_id/旧唯一约束并建新 partial unique；迁移前确认所有 snapshot.run_id 依赖改 `(tenant_id,snapshot_id)`；迁移后引用/清理锁协议测试 |

**索引迁移清单（匹配现存查询谓词，均走 partial/表达式索引）**

| 表 | 索引/变更 | 匹配查询/原因 |
|---|---|---|
| `runtime.conversation` | 删除 `ix_conversation_tenant_user_agent_update_time`（生产扫描 0–105 次、无关键排序依赖）；保留 `update_time` API 语义但恢复 HOT；列表按 `last_message_at` 已有排序继续使用，不改变语义；表 `fillfactor=80` | 事件批只更新 `last_seq`（`update_time` 不再被索引阻挡 HOT）；`conversation_recency_key()` **不改为 `last_message_at`**（后者不覆盖助手完成时序，会改变会话排序语义），见 canonical_event recency 索引；生产 `conversation` 目前 seq_scan=0，索引变更需 EXPLAIN 验证 |
| `runtime.canonical_event` | `ix_canonical_event_summary(tenant_id,conversation_id,seq DESC) WHERE event_type='CONTEXT_SUMMARY' AND is_deleted=false`；`ix_canonical_event_memory_resume(tenant_id,conversation_id,seq DESC) WHERE event_type='MEMORY_RESUME_OPTIONS' AND is_deleted=false`；`ix_canonical_event_artifacts(tenant_id,conversation_id,seq DESC) WHERE event_type='ARTIFACT_CREATED' AND is_deleted=false`；**`ix_canonical_event_stream_retention(tenant_id,create_time,id) WHERE stream_type IS NOT NULL AND event_type <> 'ARTIFACT_CREATED' AND is_deleted=false`**；**`ix_canonical_event_visible_retention(tenant_id,create_time,id) WHERE event_type IN ('USER_MESSAGE','ASSISTANT_MESSAGE') AND stream_type IS NULL AND is_deleted=false`**；**`ix_canonical_event_user_message_recency(tenant_id,conversation_id,create_time DESC) WHERE event_type='USER_MESSAGE' AND is_deleted=false`** | 生产 `canonical_event` 321MB，短窗 `seq_scan=73/seq_rows=14M`（长窗口 2,979/585M），每次约扫 19 万行；补流增量与可见历史两类 retention 索引；摘要/恢复选项按实际查询谓词精确匹配；`conversation_recency_key()` 保持 USER_MESSAGE 语义并重写为可命中 recency partial index 的查询（GROUP BY/lateral max 替代无索引相关子查询） |
| `runtime.tool_result_inbox` | `ix_tool_result_inbox_late_unmaterialized(create_time,id) WHERE late=true AND materialized=false AND is_deleted=false` | 匹配 `_late_batch` 查询（旧 partial 谓词为 `late=false` 相反）；生产 idle `seq_scan=83,686`（reset 后短窗 1,871），补此索引/收敛循环 |
| `runtime.memory_consolidation_job` | `ix_memory_job_claim_global(next_attempt_at,create_time,id) WHERE status IN ('PENDING','RETRY') AND is_deleted=false`；`ix_memory_job_lease_global(lease_until,create_time,id) WHERE status='RUNNING' AND is_deleted=false` | 无 tenant 谓词的全局 claim/过期清扫；保留/调整旧 tenant 索引避免重复 |
| `runtime.user_memory` | `ix_user_memory_expiry_global(expires_at,tenant_id,user_id) WHERE expires_at IS NOT NULL AND is_deleted=false` | `expire_memories` 无 tenant 前缀，原索引无法用 |
| `runtime.run_interrupt` | `ix_run_interrupt_confirm_expiry_global(expires_at,id) WHERE interrupt_type='MEMORY_CONFIRMATION' AND status='WAITING' AND is_deleted=false` | `expire_confirmations` 全局到期查询 |
| `runtime.channel_notification` | `ix_channel_notification_retention(tenant_id,create_time,id) WHERE delivery_state IN ('DELIVERED','NOT_REQUIRED') AND is_deleted=false`；`ix_channel_notification_conversation(tenant_id,user_id,conversation_id,seq) INCLUDE (read_at) WHERE is_deleted=false` | 生产 `channel_notification` 短窗 `seq_scan=64/seq_rows=120k`（长窗 2,760/5.15M）；该索引同时覆盖 `_notification_snapshot` 的 `max(seq)`/unread count（index-only，谓词与列投影精确匹配）与 `_unread_conversation_ids` 的未读 EXISTS；流式清理走 retention partial index |
| `runtime.channel_upload` | `ix_channel_upload_expiry(tenant_id,expires_at,id) WHERE is_deleted=false` | 清理查询 `tenant_id + expires_at <= now ORDER BY expires_at,id`（生产循环按当前租户），现有 `(tenant_id,user_id,entry_id,expires_at)` 无法在 tenant 后直接按 expires 排序 |
| `runtime.run_record` | 新 `ix_run_record_running(id) WHERE status='RUNNING'` 替代 `ix_run_record_running_lease_until`；`fillfactor=80`；`ix_run_record_claimable(status,update_time,id) WHERE status IN ('CREATED','WAITING_TOOL') AND is_deleted=false` | 续租只更新未索引列从而 HOT；生产 `run_record` 短窗 `seq_scan=56/seq_rows=92k`（长窗 1,457/2.39M），claim 查询需匹配 partial index；`ix_run_record_running_lease_until` 生产 scan≈5,884 需替换后 EXPLAIN 验证 |
| `runtime.run_continuation` | `ix_run_continuation_claim(tenant_id,run_id) WHERE is_deleted=false`（若与 `uq_run_continuation_run` 语义重叠则不重复，采用现有唯一索引/改写后的 EXISTS 谓词）；`claim_continuation` 改写：拆 ready-now 与 waiting/delayed 两个查询分支，或把 `RunContinuation` outerjoin 改 `EXISTS` 半连接，使 `_ready_predicate`/租户/run 谓词命中 partial/唯一索引而不是扫整表 outerjoin；与 `ix_run_continuation_ready` 去重 | 生产 `run_continuation` 短窗 `seq_scan=78/seq_rows=126k`（长窗 7,963/12.9M），每次约扫 1,626 行；锁定/领取顺序不变；以 EXPLAIN 验证无全表/outerjoin 扫描 |
| `task.task_schedule` / `tool_control_outbox` / `task.result_outbox` / `message_delivery` 等轮询 | 复核查询与已有 partial index 是否匹配（生产短窗 tool_control_outbox seq_scan=1,861、runtime_result_outbox=1,403、task_schedule=288；部分为空表 seq scan）；对 1s/5s 循环改用事件唤醒 + 慢轮询/leader-only（按 §3.3 分类），空表小表不必盲目加索引，但需 EXPLAIN/统计确认 | 降低 8 Runtime/4 Worker 副本空转；`task_queue_depth`/`runtime_queue_depth` 保持每 Pod 发布 |
| `runtime.model_call_lease` / `model_capacity` / `model_dispatch_state` | 随模型控制迁 Redis **删除**，不为它们新增索引 | 生产 `model_call_lease` 13MB/32k 行，短窗 `seq_scan=14/seq_rows=451k`（长窗 45M）；设计直接消除这三张 live 表 |
| `runtime.model_call_evidence` | 新表（见上）精简字段：PK=call_attempt_id（不建重复 attempt/reservation 唯一索引）；`ix_model_call_evidence_open(tenant_id,id) WHERE state IN ('ACTIVE','UNKNOWN')`；`ix_model_call_evidence_settled_retention(tenant_id,retention_until,id) WHERE state='SETTLED'`（恢复 replay/window + 清理同一索引）；不建 lease_until 索引/无无效全状态 partial；状态切换一次索引维护；保留期按 `retention_until` leader 清理；单看完整 INSERT/UPDATE/清理 WAL、索引体积与 HOT 比率，不靠删旧表直接证明收益 | 支撑三分类（两 PG 读取集合）自动重建、初始租约/过期判定、Task actor 权限与 Redis 结算证据对账；每调用新增精简 INSERT+终态 UPDATE（优先与模型审计同事务），renew 零 PG IO，dispatch 历史不持久化；成本计入 NFR-PERF-01 完整呈现 |
| `control.skill_draft`（Console schema） | 专用测试占用字段（`test_lease_owner_token`/`test_execution_id`/`test_run_id`/`test_lease_until`）+ 草稿行短事务占用/释放/删除同锁检查；不需要 Redis draft key | 替代跨 Shell advisory 长事务与 Redis draft lease 风险；Console 与 Runtime 共享 PG 权威边界 |
| `task.task_execution` | **不新建 `task_execution_lease`**；新 `ix_task_execution_running(id) WHERE status='RUNNING'` 替代 `ix_task_execution_running_lease_until`；`fillfactor=80`；已有 `ix_task_execution_status_not_before_priority_create_time`、`ix_task_execution_waiting_external_sweep` 生产在用（短窗 scan≈1,081/564），claim/queue depth/async_sweep 以 EXPLAIN 复核是否需补 `(tenant_id,status,not_before,id)` 等 partial index；保留任务树锁序 | 生产短窗 `task_execution seq_scan=216/137k`（长窗 8,315/5.3M）、`ix_task_execution_running_lease_until` scan=0；心跳通过移除 lease_until 索引恢复 HOT，不拆事实源 |
| `task.task_execution_checkpoint` | 现有 `ix_task_execution_checkpoint_exec(execution_id,checkpoint_no DESC)` 足够取最新；停止更新并删除 `TaskExecution.last_checkpoint_id`；恢复/等待读最新 checkpoint 行；`TaskCheckpointStore.persist` 移除 `TaskExecution` 行锁后对 checkpoint 的冗余 `FOR UPDATE` | 消除每次 checkpoint 宽行 UPDATE 与多余锁/查询 |
| `runtime.runtime_snapshot` | 唯一 `(tenant_id,content_hash) WHERE is_deleted=false`（`uq_runtime_snapshot_tenant_content_hash`，原 `uq_runtime_snapshot_run_id`/`run_id` 删除）；**删除冗余 `ix_runtime_snapshot_content_hash`**（新唯一索引已覆盖 content_hash 查询）；配合引用清理的 `run_record/run_continuation/memory_consolidation_job` snapshot_id 索引；读路径按 `(tenant_id, snapshot_id)` + 所需列并过滤 `is_deleted=false`；同时执行存量去重迁移（§3.5 上） | 生产 39.7MB / 1,649 行 / 112 个 hash（93.2% 重复）；共享可省约 35MB 重复行与重复 INSERT/WAL/TOAST；读放大由列裁剪解决；hash 覆盖全部列（含 schema_version/revisions/catalog/policy/prompt_template_version） |
| `runtime.egress_audit` 等审计表 | 复核 61MB 体积与短窗 `seq_scan=12/seq_rows=1.0M` 来源（egress/audit 查询或清理）；仅在 EXPLAIN/统计归因明确后补匹配索引/cleanup 条件；审计表/索引膨胀与增长纳入只读探针/监控，**不在无合规保留策略前盲删审计历史** | 生产大表/大索引膨胀观察项；配合审计批写减少 WAL/TOAST 写入；列入 preflight EXPLAIN 与运维观察，不凭猜测建索引 |
| `runtime.artifact` | 新增唯一 partial 表达式索引 `uq_artifact_output_registration(tenant_id,run_id,checksum,(metadata_json->>'relative_path')) WHERE is_deleted=false AND artifact_type='OUTPUT'`，覆盖 `find_registered` 与并发生成幂等；`find_artifact`（relative_path+source）复用现有 `ix_artifact_run`（按 run_id 局限少量产物），必要时再按查询验证；`SkillOutputArtifactRegistrar.register` 在**一个事务**内查找/写文件/`INSERT ... ON CONFLICT DO NOTHING RETURNING`/冲突回读并清理多余存储文件，不再两次 session | 消除每文件两次 session+commit 与重复产物卡；保持产物交付/下载面与 metadata 契约不变；并发同一输出只有一个行，失败清理文件并显式报错 |
| `runtime.tool_control_outbox` 等 outbox/调度表 | 不预先盲建宽索引：待发/租约条件由 wake hint + 多 Pod claim 驱动，`ControlDispatcher` 改用 PG 时钟、cursor 仅整批推进（空批清 cursor 且本轮不二次扫描），若 EXPLAIN 证明仍有 seq scan 再补与 `PENDING/not_before/lease_until` 谓词匹配的 partial index；task/schedule 相关已有索引按基线 EXPLAIN 复核 | 消除每空 tick 双查询与无证据索引写入开销；调度/投递仍由 PG 权威条件更新保证 |

> 所有索引迁移在正式实施前以 `EXPLAIN (ANALYZE, BUFFERS)` 校验实际查询使用（生产 PG 15.5 无 `pg_stat_statements`/`pg_stat_io`，本地/staging 可用 `pg_stat_statements`；生产用 `pg_stat_user_tables`/`pg_stat_user_indexes`/`pg_stat_wal` + 慢日志）；不保留未使用索引；已有同名/等价索引通过迁移 preflight 检查避免重复（如 `ix_task_execution_checkpoint_exec` 等已有索引不重复建）。`CREATE INDEX CONCURRENTLY`/删除旧索引/删列/删表分阶段执行，见 §4.4；生产 `alembic_version=0067`，仓库 head `0070` 必须纳入发布顺序。

**容量预估（修订）**：Redis 控制 key 与活跃调用、资源、UNKNOWN 上限成正比；单租户 194 次调用/33s 基线约 1k Redis 命令，控制值 MB 级以下；活跃 key 无被动 TTL，leader 经 active:expiry/unknown:index/settled:index/bounded SCAN 清理空闲/旧 gen；**`SETTLED` tombstone 数量 ≈ 每秒完成调用数 × 有效保留时间**（不是只按并发）；**PG `model_call_evidence` 行数 ≈ ACTIVE + UNKNOWN + 保留期内 SETTLED**，leader 按 `retention_until` 批量清理；按每调用 evidence INSERT+终态 UPDATE+审计 INSERT（可能合并）完整计量写/WAL/索引/清理（195 次调用约 195 INSERT + 195 终态 UPDATE + 195 审计 INSERT，不能再只看活跃并发）；Snapshot 去重/读列、事件/审计/workspace 行数不减少但事务/索引/WAL 减少。

### 3.6 接口设计

本需求主要改内部函数/库接口（形态 C）；HTTP 公开/内部路径保持既有契约但语义由 PG 切换为 Redis；不新增对外 UI API。

#### 形态 C：内部端口/服务接口

| 接口 | 入参 | 返回 | 错误/语义 |
|---|---|---|---|
| `ModelControlService.reserve(tenant_id, lease_owner, request, candidates, policy)` | 既有 request + 当前配置候选 DTO（短 PG 事务对容量相关配置行 `FOR SHARE`） | `CapacityReservation` + 选中成员 | 短 PG 事务 `FOR SHARE` 配置行→Redis RESERVE Lua（显式 KEYS；`AUTO_RECOVERING` 返回可重试）→同事务提交精简 `model_call_evidence`（含 Task actor/初始 lease_until/deadline）后才返回 allocation；证据失败 release_unsent 并报错绝不发上游；reject 超过原 deadline/以更晚 deadline 延长同 attempt；不做 WAIT；返回 reservation routing identity 支持后续 API 一次定位 |
| `ModelControlService.renew(tenant_id, call_attempt_id, epoch, lease_owner, deadline_at?)` | 同上；使用 lease 冻结 `deadline_ms`（不接受放宽/延长） | `CapacityRenewal` | **只核 Redis 显式 KEYS（零 PG IO，不更新 PG evidence）**；内部 allocation 上下文直接 1 次 Lua，API-29 由 reservation routing 映射 1 次读取再 Lua（≤2 Redis RTT）；失约/过期/非 ACTIVE/原 deadline 过→`MODEL_CALL_LEASE_LOST`，本地有界停手；支持重建后初始 lease 有效的 ACTIVE 续租；`AUTO_RECOVERING` 可重试 |
| `ModelControlService.settle(tenant_id, call_attempt_id, settlement)` | 既有结算 DTO + 可选调用方 session/完成事务 + 受信证据/未派发证明 | `CapacityRelease` | **PG 前置校验**：PG 短事务条件 UPDATE/RETURNING 校验 tenant/attempt/owner/actor/epoch/state/证据合法（SUCCEEDED/FAILED 需完成证据；NOT_SENT 仅 ACTIVE+可信未派发；PG/Redis UNKNOWN 禁止覆盖；相同结果幂等、矛盾拒绝且 PG 不改），提交 evidence 终态与模型审计/完成事实后，再 Redis SETTLE 严格使用已提交 outcome/usage；PG 失败保守保留；Redis 失败 caller 重试/崩溃后 SWEEP 对账；内部证据对账独立受信标记，公共 API 拒 UNKNOWN+NOT_SENT；API 映射 1 次读+1 Lua（≤2 RTT），内部上下文直接 Lua |
| `ModelControlService.mark_unknown(tenant_id, call_attempt_id, epoch, lease_owner)` | 同上 | `CapacityRelease` | ACTIVE→UNKNOWN，保留容量；不释放；**PG first**：先对 PG evidence state ACTIVE→UNKNOWN 条件提交成功后再 Redis mark_unknown；PG 失败不置 Redis UNKNOWN/可重试；未更新/失败时恢复按初始 lease_until 过期/未知保守解释为 UNKNOWN；外部 API 仍拒 NOT_SENT |
| `ModelControlService.sweep_expired(tenant_id, limit)` | leader PG 控制配置 distinct tenant_id + 有界游标 + 批上限 + unknown 轮转游标 | 统计 | leader-only 按批：过期 ACTIVE + `unknown:index` 有界轮转 UNKNOWN 合并 ids（无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG）→批量 lease/routing→PG evidence 按 PK `id=ANY` 批量查→终态 SETTLED 证据按已提交 outcome/usage 幂等内部对账释放（NOT_SENT 仅内部受信、单调），无终态保守保留（ACTIVE 过期 PG-first 标 UNKNOWN 再 Redis mark，未完成 UNKNOWN 不重复 UPDATE、不按年龄释放）；evidence 清理在必要对账后且 Redis 无待释放占用/可用时执行；过期 ACTIVE 无 PG evidence 时触发既有租户恢复流程（不直接释放/不标 UNKNOWN、栅栏后仍无证据排除预占、PG 失败/事务未结束/真实 UNKNOWN 不释放）；不逐 attempt 网络/PG 调用 |
| `ModelControlAdminService.settle_unknown(tenant_id, call_attempt_id, actor_user_id, action_id, evidence/override_reason)` | 租户/attempt/管理员 actor/动作幂等 ID/证据或显式管理覆盖原因 | `CapacityRelease` + PG 管理审计结果 | **PG-28 顺序**：Console 管理员鉴权/租户校验→写 `control.config_audit_log` 授权审计并 **COMMIT**（确定性 PK=uuid5(tenant+action_id)，绑定 tenant/actor/attempt/操作类型/证据摘要/override 原因；同 action_id 已有记录内容不一致拒绝，主键冲突不直接继续）→Runtime PG 条件更新 evidence 终态（UNKNOWN→SETTLED 校验管理员授权事实/action_id/身份/证据）COMMIT→Redis SETTLE 幂等（按已提交 outcome/usage）→Console 写结果审计（确定性 PK=uuid5(tenant+action_id+result)，可幂等补写）；授权审计失败不释放；Lua/审计失败可同 action_id 重试且内容绑定一致；普通 API 仍拒 UNKNOWN+NOT_SENT；无后台队列 |
| `ModelControlDrainReader.has_live(tenant_id, credential_id?, quota_group_id?)` | 资源身份 | bool | Console 排空检查；校验 meta 存在/server_run_id 匹配/`control_state=READY`（非 AUTO_RECOVERING）；Redis 不可用/缺失/恢复中→fail-closed 错误不返回 false；仅在既有 `requires_drain` 规则成立时调用（扩容/同目标轮换/紧急停用不调用、不阻塞在途）；在 Console 配置行 `FOR UPDATE` 事务内调用 |
| `RuntimeSnapshotStore.insert_shared(snapshot)` / `load_columns(snapshot_id, tenant_id, columns)` | Snapshot 内容（无密钥）/引用与所需列 | 共享 snapshot id/窄投影 | `(tenant_id, content_hash) WHERE is_deleted=false` `ON CONFLICT DO NOTHING RETURNING`，冲突读回 `FOR KEY SHARE` 并逐列校验；调用方同事务持有快照行锁到引用提交；读按 tenant+id 只选所需列；清理 `FOR UPDATE`+三类引用 NOT EXISTS |
| `ModelConfigReader.read_candidates_for_reserve(...)` | tenant/model/frozen member refs；Task 额外 execution_id/actor | 当前 live 配置 DTO | **在调用方短 PG 事务内对全部容量相关配置行 `FOR SHARE`**；与 Console 所有影响 reserve 的变更 `FOR UPDATE` 串行；跨租户/缺行/禁用映射错误；不缓存跨调用；只跨一次有界 Redis reserve+证据提交；排空业务规则由既有 `requires_drain` 决定，不扩大 |
| `TaskCapacityAuthorizer.authorize_reserve(...)` | tenant, task_execution_id, actor_user_id, frozen target | 校验结果/当前 target/actor | reserve 时一次 PG 复核 Task 归属/actor/当前 target（配置 `FOR SHARE`），actor/execution/owner 写入 evidence 和 Redis lease/reservation routing；renew/settle 只核 Redis/evidence 冻结 actor（不读 PG Task 行）；**Task 软删/终态后 reserve 拒绝，存量 renew/settle 允许用于释放/收口（按冻结 actor 验证，E-09）** |
| `EventBatcher.submit_group(entries: Sequence[EventBatchEntry])` | 同 Run/同 conversation 有序事件组；边界前不得有新副作用 | `Sequence[int]` | 单事务源锁（只读 fence 列）/身份/lease 校验、更新 last_seq（`update_time` 保留语义删索引 HOT）、批插事件、提交后按会话去重唤醒；失败整组回滚；idempotent source 复用 seq；**只对已就绪并发请求微批（跨 Run 合并、串行组不自等、低并发/无其他就绪直接 flush、flush_now 不入窗口）**；副作用前先提交意图/前置事件（仅已有 ToolOperation 异步工具维护 intent；同步工具不新增）；完成边界结果/审计/事件按调用方事务原子提交；delta/SSE 不延迟；协议§3.6 |
| `TaskEventBatcher.submit_group(tenant_id, execution_id, events)` | 同 Execution 有序事件组 | `Sequence[int]` | 单事务一次 TaskExecution/租约校验+锁、max(seq)/连续 seq、批插 task_event；提交后唤醒；失败整组回滚；工具派发/下一模型调用/结算/checkpoint/终态/人工等待/关闭前先提交；同步工具不新增 ToolOperation；副作用后崩溃按既有恢复语义；delta 不延迟 |
| `SkillOutputArtifactRegistrar.register(output)` | 已有 `OutputFile`（路径/大小/checksum）与读取快照数据 | artifact id | 单事务：按唯一表达式索引查询同 Run 同路径同 checksum；未命中写文件后 `INSERT ... ON CONFLICT DO NOTHING RETURNING`，冲突读回已有行并清理本次多余文件；文件写/DB 失败清理并显式 `ARTIFACT_WRITE_FAILED`；返回既有 deliver_artifact 路径 |
| `TaskCheckpointStore.persist(checkpoint)` | Kernel checkpoint 状态 | checkpoint_no | 单事务一次租约/身份校验、取下一 no、插行；不更新 `last_checkpoint_id`/不重复 `FOR UPDATE`；`_write_checkpoint` max(seq) 折入；可与同边界事件合并事务 |
| `AuditBatcher.record_* / flush_boundary(run_id)` + `RuntimeAuditWriter.record_tool_calls(entries)` + `CompletionEvidenceWriter` | 既有审计字段；entry 关联 Future/请求上下文/稳定 ID；**支持调用方 AsyncSession（session-aware batch write）**；model 完成证据参数（attempt/outcome/usage/retention） | 写入结果/失败显式上抛 | **事务归属**：工具回合多 ToolCallAudit 批插到工具结果事务（调用方 session）；已有完成事务的 model 审计用该事务（evidence 终态若对应模型调用优先同事务）；独立/Probe 无事件事务审计交 AuditBatcher 合并已就绪同表请求；EgressAudit 按请求前后契约独立批处理；**主事务持行锁/未提交时不得调用 AuditBatcher**；模型完成证据+模型审计在 PG 短事务先提交再 Redis SETTLE；entry 入队前稳定 ID、重试/不确定复用、同表分类、低并发直接 flush、有界背压、提交成功唤醒、坏行回退单条隔离、关闭 drain、无 Redis 队列/双写/补偿链、移除未接线 EgressAuditSpool |
| `WorkspaceStore.acquire_with_quota(...)` / `finish(lease, scan_usage)` | 既有参数；workspace metadata/usage 同一适配器事务内完成 | `WorkspaceLease`（含 warning） / `WorkspaceUsage` | acquire+quota 1 事务（合并 workspace upsert/lease upsert/usage 读取与配额校验）；finish=usage 条件更新（值变化才写）+ lease release 1 事务；FS 失败补偿；配额拒绝 `WORKSPACE_QUOTA_EXCEEDED`；调用方 Shell/Skill/Draft 三处统一改造 |
| `ConsoleDraftTestOccupancy.acquire/release`（Console 内部 HTTP） | tenant/owner/agent/draft_id/execution/run/完整绝对操作期限 | owner token/expires_at/归档快照（或释放结果） | Console 短事务锁 `control.skill_draft` 行 `FOR UPDATE`：acquire 校验未删/无未过期占用→写专用占用字段（`test_lease_until` 覆盖获取归档/解包/workspace/命令/差异/回写/释放绝对期限+安全裕量）+同事务返回归档；Runtime 启动前检查剩余预算、超时停止、不回写；release compare-token 短事务；delete/archive 同锁 busy/过期按 PG 时钟回收；无跨 Shell PG 事务/连接、无 Redis draft lease |
| `LeaderElector.acquire/renew/release` | loop name/scope（含模型控制恢复每租户/槽）/owner/ttl | leader bool/token | Redis Lua compare-owner；失约停止破坏性循环；恢复 leader 失约由下一 leader 幂等重做 |
| `WakeHint.publish(topic, hint)` / `subscribe(topic)` | 封闭 topic（`continuation`/`late_results`/`control`/`delivery`/`memory`）+ 轻量 hint（无业务 payload） | 无/本地 event | 本地按 topic 维护 waiter；Redis 单 Pub/Sub 连接携带 topic（或同连接订阅所需 topic）；仅对应 durable writer commit 点 arm，且只在最外层提交发布（忽略嵌套 SAVEPOINT after_commit、回滚丢弃、Session 不跨事务继承、发布期间新 topic 保留）；不建持久 token 列表/通用 WakeupBus；丢失/订阅失败由有界慢轮询兜底 |
| `EventTailHub` SSE stop | conversation/run 订阅、活跃 Run 集合 | 批次或终态 | 共享追尾 channel 一次判定终态；空闲兜底按进程/共享 channel 的活跃 Run 集合一次 `ANY(:ids)` 批量查 status/cancel（不是每个订阅者每空批各查）；终态事件立即停；重连按游标补读 |
| `ModelCallEvidenceStore` | 精简证据字段（PK=call_attempt_id；Task actor/资源/owner/workload/reserved_tokens/issued_at/初始 lease_until/deadline；state/outcome/usage/retention_until；不存 dispatch 历史/计数/续租） | 证据状态/批量读取结果 | reserve 返回 allocation/发上游前同配置短事务插入提交；同 attempt replay 校验不改写/延长原 deadline，超期拒绝；PG 终态前置校验（identity/state/证据/矛盾/幂等）条件更新后交 Redis SETTLE；PG state UNKNOWN 先于 Redis UNKNOWN；SWEEP 批量按 PK 查终态且未完成 UNKNOWN 不重复 UPDATE；不保存密钥/正文；失败显式不先发上游 |
| `ModelControlRecovery.rebuild(tenant_id, recovery_id)` | 租户、recovery_id/gen、leader token、READ COMMITTED 恢复栅栏配置锁 | 两 PG 读取集合重建统计/READY | leader-only：AUTO_RECOVERING→READ COMMITTED 配置行 `FOR UPDATE` 等待在途 reserve 短事务→**新 SQL 语句**读两 PG 集合（open ACTIVE/UNKNOWN UNION ALL SETTLED retention_until>now；逻辑分窗口/重放；复用小索引/不重复窗口）→释放 PG 锁→分批种子 Redis（仅初始 lease_until 有效 ACTIVE；过期 UNKNOWN 且 PG 先标 UNKNOWN；replay-only 紧凑墓碑/reservation；dispatch 重置）→REBUILD_FINISH READY；失败/失约幂等重做；不逐 attempt 网络调用；无人工 reset；栅栏后重查仍无 PG evidence 的旧预占（未提交证据绝不派发）排除/释放容量，PG 失败/事务未结束不 READY/不释放 |
| `CompletionEvidenceWriter.finalize(attempt/settlement, session?, audit)` | 既有结算结果/usage/outcome + 可信证据/未派发证明 + 可选调用方事务 + 模型审计条目 | PG commit 完成或显式拒绝 | PG 短事务对 evidence 做条件 UPDATE/RETURNING（校验 tenant/attempt/owner/actor/epoch/state/证据；同结果幂等、矛盾拒绝；NOT_SENT 仅 ACTIVE+可信未派发且不覆盖 UNKNOWN；SUCCEEDED/FAILED 需完成证据；UNKNOWN→SETTLED 单调），与模型审计/完成边界事实同事务提交；有调用方 session 用该 session（不嵌套），独立/Probe 无事件事务可 AuditBatcher 批合并；**COMMIT 成功后才允许 Redis SETTLE**，Redis 使用已提交 outcome/usage；不得持锁主事务等待批处理器 |
| 读路径/时钟/通知补充 | `conversation_recency_key` 保持 USER_MESSAGE 语义并走 partial index；`memory_cache.read_scope_version` 实时无 TTL；`NotificationPublisher` 单次连接往返顺序 SET→PUBLISH；`MessageDeliveryPump.claim_due`/`ControlDispatcher.claim` 折叠 PG 时钟且 cursor 空批不二次扫描；`_write_checkpoint` max(seq) 折入；心跳单语句 RETURNING | 既有参数/返回 | 语义不变；往返/空查减少；失败显式告警；PG 兜底 |

#### 事件、完成证据与审计边界协议（v0.7 对齐）

**Run `EventBatcher` / `TaskEventBatcher` 组批与边界**

- **缓冲对象与微批等待**：只缓冲同 Run/Execution 回合内的非 delta 机器事件；用户可见 delta/SSE 帧不进入延迟批。微批等待只合并已提交且可合并的并发请求（允许跨 Run/已就绪事件），`submit_group` 一次提交整个边界组，不等待串行生产者下一次提交；低并发/无其他就绪直接 flush，`flush_now`/首边界事件不入无收益窗口；保留适当跨请求批收益，不追求等待全部归零。
- **边界前 flush 与副作用**：工具派发/执行前、下一上游模型请求前、checkpoint、interrupt/continuation/人工等待、终态、进程关闭前 flush 并确认 commit；**副作用前先提交意图/前置事件：仅已有 ToolOperation 的异步工具维护既有 intent（ToolOperation/事件），同步执行工具沿用既有事件/结果边界，不为了形式统一新增 ToolOperation**；工具结果、tool 审计、完成事件在完成边界同一调用方事务/组提交；模型调用先提交 model.started 意图，结果/模型完成证据/模型审计/完成事件按调用方事务在完成边界提交。
- **事务与崩溃语义**：组内连续 seq/组间单调；失败整组回滚并抛错；delta/SSE 不延迟；边界 flush 前未提交组只丢尚无新副作用的组；**副作用开始后意图已提交，副作用后崩溃而结果/完成组未提交时不假定无副作用，按既有 ToolOperation/result inbox/lease reclaim/unknown 恢复，不盲目重放未知非幂等副作用**；进程关闭未提交 Future 显式失败。

**模型完成证据、审计与 Redis 释放顺序（PG-16/PG-19）**

1. 模型调用得到真实结果（成功/失败/NOT_SENT）→ 进入 **PG 完成短事务**：先按 tenant/attempt/owner/actor/epoch/state/证据合法性条件 `UPDATE ... RETURNING` 更新 `model_call_evidence` 终态/outcome/usage/retention_until（SUCCEEDED/FAILED 需完成证据；NOT_SENT 仅 state=ACTIVE+可信未派发证据、不得以陈旧 ACTIVE 覆盖 Redis/PG UNKNOWN；相同结果幂等回放、矛盾结果拒绝且 PG 不改；TRANSITION ACTIVE/UNKNOWN→SETTLED 不可逆），并写入对应模型审计/完成边界事实（已有事务通过 `CompletionEvidenceWriter`+AuditBatcher session-aware 在同一事务；独立/Probe 无事件事务由 AuditBatcher 合并已就绪请求；**不得在持锁主事务中调用/等待 AuditBatcher**）。
2. PG COMMIT 成功后才允许调用 Redis `SETTLE` 幂等释放，且 Redis 严格按 PG 已提交的 outcome/usage 释放（不采用与 PG 不同的调用方结果）；PG 提交失败/校验冲突保守保留容量（不返还成功、不赌 Redis 释放）；PG commit ack 丢失时同 attempt 重试复用原终态/usage。
3. Redis SETTLE 失败：调用方重试；进程崩溃由 `SWEEP_EXPIRED` 合并过期 ACTIVE 与 `unknown:index` 有界轮转 UNKNOWN 批次，批量按 PK 查 PG 终态证据并幂等对账释放（初始 ACTIVE/UNKNOWN/重建后 UNKNOWN 均覆盖；无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、未完成 UNKNOWN 不重复 UPDATE、不按年龄释放、evidence 清理不早于必要核对）；NOT_SENT 只在受信内部证据对账允许，公共 API 仍拒 UNKNOWN+NOT_SENT；无法证明远端结束保留占用。

**AuditBatcher 事务归属与错误隔离**

| 场景 | 提交方式 |
|---|---|
| 同一工具回合多个 ToolCallAudit | 直接批插到对应工具结果事务（调用方 session，一次多行 INSERT） |
| 已有完成事务的模型审计 | 使用该完成事务写入（同一 session；与 evidence 终态优先同事务） |
| 独立模型调用、Probe、无事件事务的审计 | session 无关的进程级 AuditBatcher 按审计表合并已就绪请求（caller await 自身 commit，session-aware 批入口可供已有事务使用） |
| EgressAudit | 按已有请求前后审计契约独立批处理（不强制并入事件事务） |

- entry 入队前预生成稳定 ID/幂等键（model audit id/egress attempt id/tool call 幂等键）；批重试或提交结果不确定时复用原 ID，`INSERT ... ON CONFLICT` 幂等；不同 Run/请求已就绪同表 entry 可合并、同表分类不混表；低并发/无就绪直接 flush；有界队列背压；调用方等待自身 entry 持久化完成；进程关闭 drain 且未完成显式失败；批失败回滚后按单条独立事务/保存点重试，健康 entry 成功、坏行仅自身显式失败+告警/`audit_write_failures_total`，不扩散；保留脱敏/唯一键幂等。
- **不在持有行锁/未提交的主事务里调用 AuditBatcher**（避免等待批处理器再申请连接/锁）；使用 session-aware 直接批写入口；EventBatcher/AuditBatcher 分别实现，不抽 GenericBatchWriter；不建 Redis 审计队列/双写/补偿链；现有未接线 `EgressAuditSpool` 本地落盘补偿路径移除/不启用。
- 不无策略删除历史审计；`egress_audit`/`model_invocation_audit`/`tool_call_audit` 体积/索引膨胀/seq scan 监控与 preflight 归因。

#### API-17 / API-29（既有 HTTP 契约，后端实现切换）

| 接口ID | 路径 | 变化 | 兼容/错误 |
|---|---|---|---|
| API-17 | `POST /internal/model-capacity/reservations`、`/{id}/renew`、`/{id}/settle` | 路由/预算：reserve 配置 `FOR SHARE`+Redis RESERVE+精简证据后才返回 grant；renew 先读 reservation routing 映射+1 Lua（≤2 Redis RTT、零 PG evidence）；settle 先 PG 条件校验/终态证据更新（identity/actor/epoch/state/证据合法/矛盾拒绝）COMMIT 后 Redis SETTLE（≤2 RTT，按已提交 outcome/usage）；AUTO_RECOVERING/重建 fail-closed 可重试 | 路径/DTO/错误码保持；`MODEL_CAPACITY_UNAVAILABLE`/`MODEL_CALL_LEASE_LOST`；证据失败不发上游；非法/矛盾结算 PG 不变 |
| API-29 | `POST /internal/model-capacity/task-reservations`、`/{id}/renew`、`/{id}/settle` | Worker 仍经内部 HTTP；reserve 配置 `FOR SHARE` 内复核 Task actor/target/revision/key/quota/limits，写 Redis lease/routing（含 actor/execution）+精简 PG evidence 后才返回 grant；renew 映射 1 次读取+Lua ≤2 RTT、零 PG evidence；settle 先 PG 校验 actor/owner/epoch/state/证据并条件更新终态+模型审计 COMMIT 后 Redis SETTLE（≤2 RTT，按已提交结果）；Task 软删/终态后 reserve 拒绝，存量 renew/settle 按冻结 actor 收口释放；非法 actor/租户/owner/epoch 拒绝且 PG evidence 不变化；AUTO_RECOVERING 可重试 | 路径/DTO/错误语义保留；不再读旧 `model_call_lease`；重建后 actor/owner/tenant 一致（E-09） |
| API-30（新增内部管理） | `POST /internal/model-capacity/admin/unknown/{call_attempt_id}/settle` | **顺序（PG-28）**：Console 管理员鉴权+租户校验→Console 授权审计 COMMIT（确定性 PK uuid5(tenant+action_id)，绑定 tenant/actor/attempt/操作/证据摘要/override；同 action_id 不同内容拒绝）→服务身份调 Runtime PG evidence 条件终态更新 COMMIT（校验授权事实/action_id/身份/UNKNOWN 状态/证据合法→SETTLED）→Redis SETTLE 幂等（已提交 outcome/usage）→Console 结果审计（确定性 PK uuid5(tenant+action_id+result)，可补写）；授权审计写失败不释放；各步失败可同 action_id 幂等重试且绑定一致；无 UI 新页面 | 非公开 API；未授权/跨租户/非 UNKNOWN/无证据且无覆盖拒绝；同 action_id 换 attempt/actor/授权内容必须拒绝；不重复释放/不丢授权；普通 API 仍拒 UNKNOWN+NOT_SENT |
| 内部草稿测试占用（新增内部） | Console `/internal/skills/drafts/{draft_id}/test-occupancy` acquire/release | Runtime 经服务身份调用；acquire 返回归档+token/expires_at（基于完整绝对操作期限）；release 按 token 释放；delete/archive 复用同一草稿行锁 | `DRAFT_TEST_BUSY`/`DRAFT_REVISION_CONFLICT`/`WORKSPACE_UNAVAILABLE`；不泄露跨租户草稿；无长事务/Redis 锁；启动前检查剩余时间/超时停止 |

**契约兼容与演进**：无外部客户直接读模型 live 表；项目明确允许排空后直接升级、无双写/双读/兼容层。API-17/29 线协议不新增兼容分支，错误码/封套沿用 `harness-api`；内部端点与 Runtime/Worker/Console 同版本发布；旧版本 Pod 与迁移后 schema 不能混跑（迁移删表/列，旧服务启动预检失败）。

### 3.7 质量实现方案

#### 失败与副作用矩阵

| 步骤 | 失败/中断后已发生什么 | 可观察结果 | 能否重试（幂等） | 证据是否保留 | 补偿 / 恢复 |
|---|---|---|---|---|---|
| 配置读取（PG `FOR SHARE`） | 未占容量/未发上游；配置行共享锁在事务内 | 读取/加锁失败或控制错误显式；不调用模型 | 可重试（无副作用） | 无（未开始） | 回退；Redis 状态不变；仅跨一次有界 Redis RPC |
| Redis reserve Lua + 证据提交 | Lua 成功=容量/lease/索引已写；证据未提交/失败时调用方不可获 allocation；证据提交后返回；响应前断连可能已写但调用方未获准入 | 证据失败→release_unsent 并显式错误，不调用模型；断连/超时可重试不自动重发；AUTO_RECOVERING 可重试；**恢复栅栏 leader `FOR UPDATE` 等待本 reserve 事务结束后才快照，证据已提交必可见，未提交则不会发上游** | 同 attempt 幂等或新 attempt；证据+lease 一致；过期 sweep→UNKNOWN；控制态不确定/重建期间 fail-closed | 证据未提交不会放行上游（无副作用）；已写 lease/证据后续由 UNKNOWN/结算 | 不 WAIT；证据失败释放未发送；恢复栅栏等待在途 reserve 事务；绝不先发上游 |
| Redis 节点重启/切主/slot 迁移/控制态丢失（`run_id` 变化） | 检测 `meta.server_run_id` 不符/meta 缺失；旧在飞仍可能运行；PG 证据存在/在途 reserve 可能尚未提交证据 | 置 `AUTO_RECOVERING`，reserve/renew 可重试 `CONTROL_RECOVERING`；leader 持 PG 恢复栅栏等待在途 reserve 事务结束后取一致快照三分类（两 PG 读取集合）重建：ACTIVE/UNKNOWN、窗口 SETTLED、replay 期 SETTLED；仅初始 lease_until 有效恢复 ACTIVE，初始过期长调用保守 UNKNOWN 保留容量；dispatch 重置；真实完成证据先 PG 后由恢复/对账释放；READY 后用户可重试/新任务；无需人工 reset | 重建幂等/leader 失约重做；不 TTL 清空、不超发、不丢在途证据 | PG 证据/审计/事件完整；旧代际隔离清理 | 重建失败/Redis 持续不可用 fail-closed；208/211 无副本控制面不可用并自动重建；不依赖 AOF/WAIT/人工运维 |
| 凭据 API-09 解析/校验失败 | 容量已占；证据已提交或未提交；模型未发送（若证据已提交） | 释放预占（NOT_SENT）并记录 attempt 证据/审计；`MODEL_CREDENTIAL_CHANGED`/`CREDENTIAL_MISSING` | 重选新 attempt；同 attempt 身份不可重发 | 证据/审计保留终态 | Lua settle NOT_SENT 释放+证据补全；释放失败 sweep 保留 UNKNOWN；恢复不超发 |
| 上游模型调用进行中 | 远端可能已收到请求/产生用量 | 响应流/错误照实；失约时取消本地读取并停手 | 不自动重复未知副作用；按既有 retry 语义 | 结算前 attempt 审计/结果按证据写 PG | renew 失败/控制不可达超过安全期限取消本地调用；UNKNOWN 保留容量；迟到 settle 幂等 |
| renew Lua | 续租可能未发生；旧 lease 即将到期 | renew 失败经有界重试后标记 lost/停本地调用；无重复计费证据 | 同 epoch/owner 可重试；过期必须停手 | 失约指标/日志；attempt 审计 | 启动时/周期 sweep 将过期 ACTIVE→UNKNOWN；不释放占用 |
| 完成证据 PG 事务 + Redis SETTLE | 结果已确定；PG 条件校验/终态/审计可能未提交、提交确认丢失、矛盾结果、Redis SETTLE 可能成功/失败/未调用、进程崩溃 | PG 前置校验失败/身份或状态/矛盾→拒绝且 PG/Redis 不变；PG 提交失败保守保留不宣告成功；PG 成功 Redis SETTLE 失败/caller 重试；崩溃/初始 Redis ACTIVE/UNKNOWN/重建 UNKNOWN→SWEEP 轮转对账按 PG 终态证据释放；UNKNOWN→SETTLED 单调；不永久占用 | PG 条件更新/同结果幂等/不同结果拒绝，ack 丢失同 attempt 复用原终态；Redis SETTLE 按已提交 outcome/usage 幂等；内部证据对账重复无害 | PG 完成证据/审计/事件持久；矛盾/非法未污染 | 先 PG 校验/提交再 Redis 幂等释放；sweep 覆盖 UNKNOWN；清理不早于核对；公共 API 仍拒 UNKNOWN+NOT_SENT；不重发远端 |
| 事件组/TaskEvent 提交 PG 与崩溃 | 事务未提交=事件组无；提交成功/唤醒失败=事实已保存；副作用前意图已提交；副作用后崩溃结果/完成组可能未提交，不假定无副作用；同步工具不新增 ToolOperation | 提交失败抛错停/重试；唤醒失败延迟；delta/SSE 不受影响；副作用后既有 ToolOperation/result inbox/lease recovery；不新增同步工具 intent 操作行 | 恢复从 PG 事实/checkpoint；source_event_id 复用 seq；幂等 | PG canonical/task 事件 seq 连续；副作用前意图/结果/审计/完成事件完成边界提交；无半批 | 追尾慢补查；关闭未提交 Future 显式失败；副作用后崩溃/审计事务归属测试不丢不重 |
| 审计批/边界提交与坏行/事务归属 | 批事务失败=该批未提交；回退单条后坏行失败、健康行提交；不改业务结果/不放行工具结果；已有事务审计用调用方 session，主事务持锁不调用 AuditBatcher | 坏行 entry 显式异常+告警/指标不扩散；session-aware 不产生嵌套事务/锁等待；事件完成与审计事务不冲突 | 稳定 ID/唯一键幂等；重试同 ID 不重复；session-aware 批写幂等 | 成功 entry 审计证据；失败无半行；不静默丢审计 | 坏行显式；边界重试；进程崩溃由 lease/reclaim 恢复；无 Redis 队列/双写/补偿；关闭 drain；移除未接线 spool |
| 证据写入/自动重建/READ COMMITTED 恢复栅栏失败 | reserve Redis lease 已写但证据失败→释放未发送；重建 leader 失败/失约；恢复栅栏锁超时/在途 reserve 卡住；READ COMMITTED 未用/误用 REPEATABLE READ/同语句 CTE 导致快照漏证据；PG 未知标记失败；证据补全滞后 | 证据失败显式拒绝不发上游；重建保持 AUTO_RECOVERING 可重试；恢复事务明确 READ COMMITTED+两 SQL（加锁后另起语句读两 PG 集合 UNION ALL），栅栏等待在途 reserve 事务结束；PG evidence UNKNOWN 提交失败不置 Redis UNKNOWN/不 READY；补全滞后保守未结算；已提交证据一致快照可见 | 证据/重建幂等；同 recovery_id/gen 安全；不 TTL 清占用 | PG 证据/控制/审计事实保留；无半重建 READY；恢复查询复用两 partial index 无额外索引/窗口重复扫描 | 失败保持可重试不返回 allocation；重建完成后自动 READY；无人工 reset；监控栅栏等待/快照分类/恢复时长 |
| 缺失 PG 证据的过期 ACTIVE（RESERVE 成功、PG 回滚/崩溃） | Redis RESERVE 成功占用容量；PG evidence 未提交且进程崩溃/回滚，无法 release_unsent；Redis 健康不触发重建；租约过期 | SWEEP 发现过期 ACTIVE 无 PG evidence 不直接释放/不标 UNKNOWN，触发既有租户恢复流程（AUTO_RECOVERING+READ COMMITTED 配置行栅栏等待在途 reserve 事务并重查）；栅栏后仍无证据=未提交证据绝不允许派发→重建排除该预占/释放容量，后续请求可准入；PG 查询失败/事务未结束/真实 UNKNOWN 不直接释放 | 恢复流程幂等/leader 失约重做；不新增表/索引/后台任务；不按陈旧证据释放 | PG 无该 evidence 属未派发事实；其他已提交证据正常恢复；不丢有效占用 | 复用现有恢复栅栏/重建；等待/失败保持保守，不直接释放容量 |
| 非法/矛盾结算污染 PG 证据 | 调用方伪造/过期 actor/tenant/owner/epoch；UNKNOWN 声称 NOT_SENT；Redis UNKNOWN/PG ACTIVE 分叉；重复结算不同 outcome/usage | PG 条件更新前置校验拒绝且 PG/Redis 容量不变（不走 Redis SETTLE 放行）；PG UNKNOWN 先于 Redis UNKNOWN/sweep 失败不置 Redis UNKNOWN；同结果幂等回放不同结果拒绝；非法 Redis 请求也不污染 | 条件 UPDATE/RETURNING 原子；幂等相同结果；冲突不改持久证据；内部证据对账独立受信标记 | PG 原终态保留；错误可观测/指标；白名单/状态机可追 | 更新语句本身为防线，不依赖提交后的 Lua 拒绝；UNKNOWN/NOT_SENT 由 PG+可信证据约束；重试正确结果或显式失败 |
| UNKNOWN 证据对账与清理顺序 | Redis lease UNKNOWN 不在 active:expiry；PG evidence 已终态但 Redis 未释放/进程崩溃；UNKNOWN 积压；evidence 到期清理 | SWEEP 从 unknown:index 有界轮转批+过期 ACTIVE 合并，批量 PG 查终态后内部幂等释放；无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG；未完成 UNKNOWN 不重复 UPDATE；不按年龄释放；evidence 清理在必要对账后且 Redis 无待释放占用/可用；不先删完成证据 | 对账按 PG 已提交 outcome/usage 幂等；清理条件包含对账完成/Redis 状态；轮转游标避免饿死 | PG 终态证据在核对前不删除；Redis 容量最终释放；无永久占用 | leader 轮转批处理；无新后台服务/队列；Redis 不可用跳过清理并告警 |
| 完成证据 PG 提交与 Redis SETTLE 间崩溃 | PG 终态/模型审计已提交；Redis 可能未 SETTLE/已 SETTLE/响应丢失；进程可能崩溃 | 重试按 PG 终态幂等；SWEEP 批核对 PG 终态证据按 outcome/usage 释放；NOT_SENT 仅内部证据对账；UNKNOWN 保留到真实证据；不永久占用 | PG 更新幂等单调；Redis SETTLE 幂等；证据对账重复安全 | PG 终态证据/审计完整；PG ack 丢失可同 attempt 重试 | caller 重试或 leader sweep 对账；不重发远端；不把维护补偿当唯一最终协议 |
| Console 配置排空竞态/行锁冲突 | 并发 reserve 持配置 `FOR SHARE`；Console 变更持 `FOR UPDATE` 后查 live 再 CAS；锁超时/Redis 排空检查失败 | 变更失败显式 `DRAIN_REQUIRED`/重试；reserve 读到旧/新配置由行锁保证二选一；不产生排空后旧配置预占 | 行锁/事务可重试；Console CAS 仍校验 revision；不双写 | 配置/审计 PG 权威；Redis live 索引一致 | 锁内检查失败回滚；reserve 阻塞后读新配置；不静默放行 |
| 管理结算（API-30） | Console 鉴权后授权审计 COMMIT；Runtime PG 证据终态/Redis SETTLE/结果审计可能失败或 Console 崩溃；同 action_id 内容不一致 | 授权审计写失败不释放；授权后各步失败可幂等重试（绑定 tenant/actor/attempt/操作/证据/override），内容不一致拒绝；Runtime PG 条件更新校验授权事实/UNKNOWN/证据/身份后再 Redis SETTLE；结果审计可补写、不宣告未授权成功 | 授权/结果审计确定 PK 幂等但必须比对内容绑定；action_id/attempt/identity 绑定；普通 API 仍拒 UNKNOWN+NOT_SENT | 授权审计提交原语先于不可逆释放并 PG 保留；结果审计可幂等补写；证据/审计完整 | 统一顺序 授权审计→PG 证据终态→Redis SETTLE→结果审计；同 action_id 换目标/actor/内容拒绝；无后台队列；不静默释放 |
| 输出产物登记并发/失败 | 单事务内文件写入后 DB 冲突或失败：存储可能存在本次新文件，DB 行未变/已由并发方写入 | 冲突回读已有 artifact id 并删除本次多余文件；失败显式 `ARTIFACT_WRITE_FAILED` | 同路径同 checksum 幂等；`ON CONFLICT DO NOTHING RETURNING` + 唯一表达式索引 | 既有产物行/文件保留；无重复卡片/孤儿文件（清理失败留 note/告警） | 重试返回同一 id；失败清理并显式报错；不影响其他产物 |
| Workspace acquire/quota 事务 | 事务失败=无目录 lease；提交后目录创建失败=lease 存在但无目录 | 失败返回 `WORKSPACE_UNAVAILABLE/QUOTA_EXCEEDED` | 重试新建或补偿 release；幂等 upsert lease | PG workspace/lease/使用量最后提交事实 | FS 失败补偿 release（尽力+告警）；lease TTL/维护清理 |
| 命令执行后 usage 更新+release | 执行结果可能已经发生，但 finish 事务失败 | 工具结果照常返回（若执行成功），usage/lease 未更新但告警 | finish 可重试/幂等（update + soft-delete lease）；lease 过期清理 | 执行结果/工具审计已提交；workspace lease 行可回查 | 维护清理过期 lease，后续执行重新统计/刷新 usage；不伪造成已更新 |
| Draft 测试占用（Console PG 短事务） | acquire 失败/忙碌未执行；获取后崩溃/超时：占用行保留但 `expires_at` 到期可回收；完整受保护链（归档/解包/workspace/命令/差异/回写）超过绝对预算则停止 | `DRAFT_TEST_BUSY`/超时/`WORKSPACE_UNAVAILABLE` 显式；无跨 Shell PG 事务/连接；不在命令启动后才发现占用临近过期（启动前检查剩余时间、timeout 收紧） | acquire/release 按 token 幂等；过期按 PG now() 回收；delete/archive 同锁竞争安全；无高频 PG 续租 | 草稿/占用/revision 在 PG；无 Redis 依赖 | 过期由操作/维护回收；Console 写回 CAS；release compare-token；超时停止执行 |
| Leader 维护循环 | raise/重启/lost lease：可能已做部分 bounded 清理 | 清理幂等（条件更新/软删），后续 leader 可重做；旧 leader 失约停止下一批 | 任务幂等；每批检查 leader token | PG 清理结果/审计仍在 | Redis leader lease TTL 自动转移；修复后重新获得；不可用则显式跳过并告警 |
| Wake/SSE/cancel hint | 发布丢失/订阅断：提示未达 | 追尾/领取/取消由 PG 慢兜底/批量查询恢复；无业务事实丢失 | hint 重放幂等；PG claim/cancel 权威 | PG 事件/状态 | 有界 fallback poll + leader 扫描；SSE 重连按游标补读 |
| 直接升级迁移/回滚 | 排空后有写入窗口/DDL 中断：迁移可能部分完成 | 迁移失败停止启动；旧镜像不可运行新 schema（预检拒绝）；数据完整以备份/事务边界为准 | 索引迁移可重跑（`IF NOT EXISTS`/名称检查）；破坏性删表单事务/备份 | 备份、迁移审计、旧审计保留 | 恢复备份 + 回滚上一版本镜像；或修复迁移重新执行；Redis 控制面维护窗空状态或运行期从证据自动重建 |
| 控制态缺失/代际不符（自动重建） | 可能已有旧调用在途且 Redis 无租约记录；PG 最小证据/在途 reserve 事务可能未提交 | `AUTO_RECOVERING` 期间 reserve/renew fail-closed 可重试；leader 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 事务结束后一致快照三分类（两 PG 读取集合）重建：ACTIVE/UNKNOWN、窗口 SETTLED、replay 期 SETTLED；仅初始 lease_until 有效恢复 ACTIVE，过期长调用保守 UNKNOWN；dispatch 重置；READY 后用户可重试/继续对话/新任务，无需运维 | 重建幂等可重试；不以 TTL 清空；leader 失约重做；完成证据先 PG 审计后 Redis/对账幂等 | PG 证据/事件/审计完整；无人工 reset | 持续 AUTO_RECOVERING fail-closed；监控恢复栅栏等待/时长/三分类（两 PG 读取集合）种子；不释放未知占用；208/211 无副本自动重建 |
| 快照共享写入/复用冲突 | `INSERT ... ON CONFLICT` 命中旧行但内容/列与待写不一致（hash 碰撞或数据损坏） | 创建 Run/记忆入队失败并显式告警，不静默复用错误快照 | 不能自动修复；需排障/迁移预检；同内容重试可幂等 | 旧行只读不变；迁移/审计日志保留 | 中止写入并告警；迁移预检同样中止；修复数据后重试 |
| 快照共享清理与引用竞争 | 清理与并发新 Run/记忆任务引用同一 snapshot 行；或新增引用与清理先后 | 创建持 `FOR KEY SHARE`（清理等待）；清理 `FOR UPDATE` 后检查三类引用 `NOT EXISTS`，有引用跳过；清理已删则创建按 `(tenant_id, content_hash)` 重试/重建，无悬空引用 | 清理幂等有界；创建重试安全；行不可变；冲突逐列校验 | 引用事实/内容 PG 保留；无共享行被误删 | 行锁串行化；不物理删除仍被引用行；备份/回滚 |

#### 并发与一致性

| 边界（await/事务/锁） | 期间什么可能变化 | 防护 |
|---|---|---|
| Lua reserve/配置/恢复栅栏/READ COMMITTED 并发 | 多实例预占；Console 配置变更；Redis 自动恢复与在途 reserve 交错；REPEATABLE READ 快照漏证据 | Redis 单线程+原子脚本；reserve 配置 `FOR SHARE` 到证据 commit；Console 变更 `FOR UPDATE` 同组行（排空仅 requires_drain）；恢复 leader 用 READ COMMITTED：配置行 `FOR UPDATE` 等待在途 reserve 事务结束后**另起新 SQL 语句**读两 PG 集合（UNION ALL，同语句快照；不得同 CTE/提前 REPEATABLE READ），AUTO_RECOVERING 期间新 reserve 不成功/不写证据，READY 后原子计数；全局锁顺序防死锁 |
| reserve 后解析凭据 | Console 轮换/停用凭据、成员变更 | reserve 前读当前 revision/key_resource；API-09 解析校验 expected_revision/key_resource，不一致释放未发送并重选（有界）；不拿新 Key 用旧槽位 |
| renew/调用中 | 进程卡顿、epoch/owner 变化、lease 过期、Redis 切主 | 每次 renew Lua compare epoch/owner/state/未过期；只前进不后退；续租不可达超过安全期限取消本地请求；sweep 只对确认过期 ACTIVE 置 UNKNOWN，保留容量 |
| settle 并发/重放 | 同 attempt 重试、迟到结算、UNKNOWN 证据到达 | Redis 原子状态机；SETTLED 幂等 `released=false`；UNKNOWN+NOT_SENT 拒绝；迟到确认只更新同租约一次 |
| EventBatcher/TaskEventBatcher 跨 Run/Execution 组批 | 期间 Run 终态/取消/lease 变化、同回合工具/模型边界 | 组批只在明确边界内；单事务固定锁序 conversation→run_record→continuation/task_execution（不引入 run_lease）；锁内复读身份/lease；失败只回滚对应组；seq 锁内连续；delta 不延迟；边界前 flush；source_event 幂等 |
| 审计微批并发/坏行/事务归属 | 多请求同批、主事务已有 session/锁、批失败、关闭/背压、矛盾结果 | 有界队列+独立 Future；session-aware 直接批写调用方事务（主事务持锁不入 AuditBatcher）；批失败回退单条坏行隔离；稳定 ID/唯一键幂等；PG 终态条件校验拒绝矛盾结果不覆盖已持久值；关闭 drain/显式失败；模型完成证据与审计同事务先 PG 后 Redis SETTLE |
| 模型证据与重建并发 | reserve 同时写证据；Redis 重建期间新 reserve/renew；结算补全证据与重建读取竞态；leader 切换 | reserve 证据与配置锁同短事务，返回 allocation 前提交；重建由 leader 锁，恢复 Lua 内原子校验实际 leader/recovery_id/gen，配置栅栏短事务后单条 UNION ALL 服务端游标一致快照读取未结算+窗口已结算证据，容量按资源聚合后绝对值 HSET/attempt 种子同值幂等、`REBUILD_FINISH` 确认种子与最终容量完整后原子切 READY；重建期间 fail-closed；结算证据补全幂等；重建期间到达的结算在 READY 后正常处理/保守 UNKNOWN，不超发 |
| 完成证据与 Redis SETTLE 并发 | 完成 PG 提交/ack 丢失、Redis SETTLE 成败/迟到、进程崩溃、sweep 对账同时发生 | PG 终态更新幂等单调（ACTIVE/UNKNOWN→SETTLED 不可逆）；Redis SETTLE 幂等；SWEEP 按 PG 终态证据内部对账可重放；AUTO_RECOVERING 期间由恢复按证据终态不计容量或 tombstone；不回退已终态 |
| PG 终态校验/UNKNOWN 标记/管理 action 绑定并发 | NOT_SENT 与 sweep→UNKNOWN 并发；Redis UNKNOWN 而 PG ACTIVE；矛盾结算重复并发；同 action_id 并发不同内容；SWEEP 对账与 evidence 清理并发 | PG evidence 条件 UPDATE/RETURNING 串行（state=ACTIVE 门槛，sweep/mark/恢复先 PG UNKNOWN 再 Redis）；NOT_SENT 不得越过 UNKNOWN；相同结果幂等/不同结果拒绝；管理 action_id 授权审计先提交并校验绑定，重复不同内容拒绝；SWEEP 对账后清理且 Redis 状态检查；不按年龄释放 |
| 管理结算先授权审计并发 | Console 管理员操作重试/崩溃、Lua 失败/成功响应丢失、结果审计失败 | 授权审计确定性 PK 写于释放前；action_id 幂等；Lua 失败无成功结果；结果审计可重放补写；不重复释放；普通 API 仍拒 UNKNOWN+NOT_SENT |
| attempt 幂等期限/清理与重放 | SETTLED tombstone 清理与迟到 renew/settle/reserve 重放竞争；长 deadline attempt | tombstone 保留 `retention_until=max(settled_at+最小保留期, deadline+结算宽限)`；窗口内幂等；清理后 renew/settle 显式 LEASE_LOST；窗口外不得复用 attempt ID；leader 清理条件检查 state/gen；测试边界 |
| 管理结算并发/重试 | 管理结算与普通结算/迟到证据同时；Redis/PG 部分成功；重复 action_id | Console 管理员+租户校验；稳定 action_id；Lua SETTLE 幂等；PG 管理审计/证据成功写入或显式重试；非 UNKNOWN/无权限/未授权拒绝；普通 API 仍拒 UNKNOWN+NOT_SENT |
| 输出产物并发登记 | 同 Run 同路径同内容同时登记、清理文件与 DB 失败交错 | 唯一表达式索引 + `INSERT ... ON CONFLICT DO NOTHING RETURNING` + 冲突回读；文件写入在 DB commit 前，失败/冲突清理本次文件；返回同一 artifact id |
| 快照共享并发 | 两 Run 同内容同时创建、清理同时扫描、Run/Continuation/MemoryJob 同时引用 | `(tenant_id,content_hash) WHERE is_deleted=false` 唯一 + `ON CONFLICT`；冲突读回 `FOR KEY SHARE` 逐列校验，持锁至引用提交；清理 `FOR UPDATE SKIP LOCKED` 再 `NOT EXISTS` 三类引用；创建与清理冲突方按 hash 重试/重建 |
| Workspace/Draft 测试并发 | 同 workspace 多 execution lease、长 Shell 与 Console 删除/归档/写入竞争、崩溃恢复、配额变化、期限临近执行 | workspace 每 execution 独立 lease 短事务；Draft Console `control.skill_draft` 专用占用字段同行锁短事务；占用覆盖完整绝对操作期限，启动前查剩余预算、timeout 收紧/超时停止；delete/archive 同锁 busy、release compare-token、过期 PG 时钟；revision CAS；无跨 Shell 事务/连接/Redis lease |
| 模型控制状态丢失/切主/READ COMMITTED 恢复栅栏/两 PG 读取集合 | 主从切换丢最近写入、Redis 重启/RDB、slot 迁移、volatile-lfu、无副本故障、leader 失约、恢复期间在途 reserve/完成/UNKNOWN 对账竞态 | Lua run_id/meta→AUTO_RECOVERING；leader READ COMMITTED 配置行 `FOR UPDATE` 等待在途 reserve 事务结束→新 SQL 读两 PG 集合（open+SETTLED retention>now UNION ALL，复用两 partial index）→释放锁后分批种子；仅初始 lease 有效 ACTIVE，过期 UNKNOWN（PG UNKNOWN 先标记）、replay-only 紧凑墓碑/reservation、dispatch 重置；SWEEP 覆盖 ACTIVE+unknown:index 轮转对账，不按年龄释放；完成证据 PG 前置校验/先提交；无 TTL 清空/无人工 reset |
| Draft 占用/删除/过期竞争 | Console 删除草稿/归档期间 Runtime 测试获取，或两个测试并发、占用过期与释放竞争 | Console `control.skill_draft` 同行 `FOR UPDATE` 短事务串行化 acquire/release/delete/archive；未过期占用→`DRAFT_TEST_BUSY`；过期按 PG 时钟可回收；release compare-token；revision CAS 防陈旧写回；无 Redis 依赖/跨 Shell PG 事务 |
| Leader 并发 | 网络分区/旧 leader 继续运行 | Redis 单 key owner token + TTL；每批/每 tick 检查仍有 owner；破坏性清理条件更新幂等、有界，不依赖时间时钟（Redis 脚本时间/租约）；失约停止 |

#### 性能设计

| 指标ID | 热点路径 | 目标/依据 | 实现方案（含放弃方案） |
|---|---|---|---|
| NFR-PERF-01/DR-001 | 模型选择/容量/租约+精简证据（每模型调用） | 消除旧三张 PG live 表控制写；**每调用保留一次精简 evidence INSERT + PG 完成终态/审计合批写（renew 零 PG IO）**，需按完整分项/总成本证明单位成功请求 PG 总 IO 净下降；Redis 延迟不成为首字瓶颈 | Redis 6.2.20 Lua 单 slot 原子（显式 KEYS）+ 配置短事务 `FOR SHARE` + reserve 成功后同事务插入精简 evidence 才发上游；完成证据+模型审计同事务 PG 提交后再 Redis SETTLE；证据表 PK=call_attempt_id、open/settled_retention 两索引、无 lease_until/重复 reservation/无效全状态 partial；dispatch 历史不持久化可重置；内部 reserve/renew/settle 1 次主要 Lua，API renew/settle ≤2 Redis RTT；不做 WAIT；完整脚本含 INFO server A/B |
| NFR-PERF-01/DR-007 | 事件写/追尾（每回合 5 事件、每轮 SSE） | 生产 `canonical_event` 321MB / 长窗 seq_rows 585M；事件批按边界成组，源锁窄列；尾读随批次数下降；conversation 更新恢复 HOT | `EventBatcher.submit_group` + 明确 emitter/queue 边界前 flush 协议 + 批内按 conversation 去重唤醒 + `_lock_sources` 只选 fence 列；删除 `ix_conversation_tenant_user_agent_update_time`；`EventTailHub` 共享追尾/终态批量判断；`_create_run` 不在 202 前等待 Redis wake RTT；放弃“仅调 EventBatcher 窗口” |
| NFR-PERF-01/DR-008 | workspace/draft 生命周期 | 每工具 workspace 5→2 事务；Draft 跨 Shell 长事务 0/连接占用 0；占用覆盖完整绝对操作期；保留配额实时与 revision CAS | workspace acquire+quota 1 事务/finish 1 事务；Draft Console `control.skill_draft` 专用字段短事务占用（非 Redis lease），期限覆盖归档/解包/prepare/命令/差异/回写/释放，启动前查剩余/超时停止，无高频 PG 续租；放弃 advisory 跨 Shell/缓存配额 |
| NFR-PERF-01/DR-006 | 模型/事件/审计/快照读与保留查询 | 长会话历史/清理/过期/迟到扫描走 partial/表达式索引；不再整行加载 24KB 快照/Run；生产 `canonical_event`/`model_call_lease`/`run_continuation`/`channel_notification` seq scan 消除 | 按 §3.5 索引清单以 EXPLAIN 验证（生产 PG 15.5 无 `pg_stat_statements`/`pg_stat_io`，用 `pg_stat_user_tables`/`pg_stat_user_indexes`/WAL/慢日志）；`get_run`/`execution_checkpoint`/memory 只选列；Snapshot 共享 + 列裁剪 + 删除冗余 hash 索引；Event/Audit 成组；`claim_continuation` 改写 EXISTS/拆分支；`channel_notification` index-only INCLUDE；`artifact` 唯一表达式索引；`memory_cache` 保持实时收敛；放弃“仅加缓存/调池/PgBouncer” |
| NFR-PERF-01 | 后台空闲/性能硬门禁 | 生产空闲采样 xact_rollback≈155/s、tup_returned≈178k/s、大量 seq scan；8 Runtime/4 Worker 不重复空扫；**性能验收为强制完成门禁（修订原则）** | P0 空闲感知池去 pre_ping；纯维护 leader-only；wake hint+慢兜底；取消/SSE 批量；HPA 每 Pod 发布；sweep/recovery 批读写不逐 attempt；**同环境重复 A/B：单位成功请求 PG 总 IO 明显下降，主要场景吞吐/成功率/关键延迟无重复退化；原始数据/分项完整呈现，近零/噪声单独解释，必要 evidence/锁分项局部上升计入总成本不机械判失败，低/高并发预算分别解释，Redis 故障与正常性能分开评价；完整 RESERVE/RENEW/SETTLE P50/P95/P99、最热 master、UNKNOWN/SETTLED/reservation/evidence 稳态内存（SETTLED≈完成率×保留时间）、证据 INSERT/UPDATE/清理 WAL/索引体积/HOT；不得靠少审计/事件/功能/并发/提前失败降 IO** |
| NFR-PERF-01/DR-011 | `RuntimeSnapshot` | 写放大+读放大 | 生产 1,649 行/39.7MB、93.2% 重复、平均 24KB/行；共享取代 35MB 重复；读路径只选列；删冗余 hash 索引；full-column hash；引用锁/物理删除/含软删引用保守保护 |
| NFR-PERF-01 | 连接池与只读会话/小项收尾/Redis 往返预算 | 去掉 pre_ping 额外事务；减少空转/时钟/重复扫描/Redis 往返；保持正常路径延迟 | 共用空闲感知池；查询合并；database_now/max(seq) 折入；_tail_stop/取消批量；NotificationPublisher 单次往返顺序 SET→PUBLISH；Pump/Control 去重复时钟/cursor 双查；AuditBatcher/finalize/证据完成可同事务合并；**Redis 往返预算：内部 reserve/renew/settle 各 1 次主要 Lua；API-17/29 renew/settle 先 reservation routing 1 次读取+1 次 Lua ≤2 RTT；sweep/recovery 批量读取+批量 Lua/种子，禁止逐 attempt 网络调用**；保留短事务不跨外部执行持连接/事务 |
| NFR-CAP-01 | Redis 控制面 | 生产 6.2.20 4 master（maxmemory≈2.79GB，used≤135MB，volatile-lfu/no AOF）；完整脚本含 `INFO server` P50/P95/P99；同租户最热 master 400/600/800 可接受；key 有界且活跃/tombstone 无被动 TTL；稳态内存估算包含 SETTLED≈完成率×保留时间与 PG evidence 行数≈ACTIVE+UNKNOWN+保留期 SETTLED | contracts 显式 KEYS/reservation routing 紧凑值；活跃/tombstone 无被动 TTL；Lua/leader 经 active:expiry/unknown:index/settled:index/bounded SCAN 清理；UNKNOWN 上限+API-30 先授权审计；旧 gen/证据终态 retention_until 清理；禁止存配置/密钥；Redis INFO 与同租户压测复测 |


**正常模型调用 IO 预算与基线估算（设计目标，非承诺；最终以同 profile A/B 实测）**

| 阶段 | PG | Redis |
|---|---|---|
| 配置读取+容量预占 | 1 个短事务（配置 `FOR SHARE` + evidence INSERT） | 1 次主要 Lua |
| 模型调用续租 | 0（renew 不写 PG evidence） | 1 次主要 Lua |
| 模型完成 | 1 个短事务（evidence 条件 UPDATE + 模型审计/完成事实，尽可能同事务） | 1 次主要 Lua SETTLE |
| API-17/29 续租 | 0 | 至多 2 次往返（routing 读取+主要 Lua） |
| API-17/29 结算 | 1 个必要完成事务 | 至多 2 次往返 |
| 空闲且无过期/待对账 | 不查询 evidence 业务行（SWEEP 无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG） | 有界检查 |

按当前 195 次模型调用基线：优化前 `model_call_lease` 相关 SQL 约 1,365 + `model_capacity` 相关约 975 + `model_invocation_audit` 195 ≈ **2,535**；优化后理想主要 SQL 约配置合并读取 195 + evidence INSERT 195 + evidence UPDATE 195 + model_invocation_audit INSERT 195 ≈ **780**，理论约 **-69.2%**。该估算不含配置锁/重试/事件/冲突/清理/审计实现差异，且 SQL 条数下降不等于物理磁盘 IO 同比例下降；性能硬门禁必须实测完整分项与单位成功请求总 IO、物理 IO、延迟/吞吐。

#### 可靠性设计

| 风险ID | 失效模式 | 影响 | 应对措施 | 验证场景 |
|---|---|---|---|---|
| RISK-01 | Redis 不可用/超时 | 模型调用无法获得新容量/无法续租 | reserve fail-closed 可重试；renew 有界重试后停本地调用；settle 保守 UNKNOWN；仅在 cache/hint 路径降级 PG 慢兜底；指标/日志 | E-01/E-02/S-04 |
| RISK-02 | Redis 主从切主/重启/slot 迁移/RDB 回退/无副本（4M2R/volatile-lfu/无 AOF） | 丢控制写入/控制面不可用；恢复快照隔离错误漏在途/错误恢复已续租调用/完成证据永久占用/非法结算污染 | READ COMMITTED 配置行 `FOR UPDATE` 栅栏等待在途 reserve 事务后新 SQL 语句读两 PG 集合（UNION ALL）；仅初始 lease 有效 ACTIVE/过期 UNKNOWN、replay 紧凑墓碑、dispatch 重置；PG 终态前置条件/条件更新/幂等/矛盾拒绝；SWEEP 覆盖 ACTIVE+unknown 轮转对账、不按年龄释放/清理不早于核对；不 TTL 清空/无人工 reset；过期 ACTIVE 无 PG evidence 触发既有租户恢复流程，栅栏后仍缺失排除预占/释放容量，PG 失败/事务未结束/真实 UNKNOWN 不直接释放；208/211 无副本不可用并自动重建；监控 | S-03/S-04/E-05/E-06/E-07/E-08/E-09/B-01/B-05 |
| RISK-03 | UNKNOWN/tombstone/旧 gen/证据积压 | Redis/PG 容量膨胀，新调用误拒；UNKNOWN 永久占用/evidence 索引写放大 | SWEEP unknown:index 有界轮转+终态证据对账释放（无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG/未完成不重复 UPDATE/不按年龄释放）；UNKNOWN 上限 fail-closed+告警+API-30 先授权/绑定 action_id；活跃/SETTLED/UNKNOWN key 无被动 TTL；leader 按 retention_until 清理且晚于必要对账；evidence 两 partial 索引/无 lease_until/无重复 reservation/无无效全状态 partial；缺失证据过期预占复用既有恢复栅栏释放不新增后台/索引；完整计量 INSERT/UPDATE/清理 WAL/索引/HOT | B-01/S-04/B-02 |
| RISK-04 | 配置读取/排空/凭据轮换竞态与排空范围扩大 | 旧配置预占；扩容/同目标轮换/紧急停用被错误阻塞 | reserve 配置 `FOR SHARE` 至 Redis+证据提交；Console 所有影响 reserve 的配置变更固定顺序 `FOR UPDATE` 同组行；排空仅既有 requires_drain；扩容/同目标轮换/紧急停用实时生效；API-09 revision/key_resource 复核；失败释放未发送；严禁 Redis 配置副本 | S-05/E-01/E-11/B-06 |
| RISK-05 | PG 事务/锁序/迁移/Snapshot/产物/Draft/证据/审计归属 | 死锁、迁移中断、引用误删、产物重复、草稿期限不足、证据写放大、审计/事件冲突、非法/矛盾结算污染 PG、管理审计丢失 | 固定锁序；READ COMMITTED 恢复栅栏与配置锁同序；PG 终态条件校验/幂等/矛盾拒绝；Snapshot 引用锁+含软删+物理删除；artifact 唯一表达式索引；Draft 完整绝对期限+短事务；证据精简/两索引/同事务完成写；AuditBatcher session 归属/主事务持锁不入队；管理结算顺序/内容绑定授权审计；0067→0069；无兼容双写 | S-06/S-08/S-09/E-03/E-07/E-09/E-10/E-11/E-12/B-04/B-06 |
| RISK-06 | SSE/取消/调度提示丢失或 leader 双写 | 流停更、取消延迟、重复清理、通知顺序错乱 | PG 是持久权威；wake 仅加速；leader compare token；每批检查；取消/终态批量 PG 兜底；SSE 游标补查；leader 失约停手；NotificationPublisher 先写水位后发布/失败显式告警；事件组边界前 flush | S-07/E-04/B-06 |
| RISK-07 | 超时/长时间工具/沙箱崩溃 | 残留占用/进程/临时目录，配额低估 | Draft Console PG 占用覆盖完整绝对链路过期回收+compare-token+启动前剩余时间检查/超时停止；workspace lease TTL/维护；finish 补偿告警；sandbox/进程组回收；审计/证据保留失败可见 | S-08/E-03 |
| RISK-08 | 秘密进入 Redis/PG/日志/Snapshot | 安全泄露违规 | Redis 只存非密控制字段；模型配置/凭据查询不落库/快照；审计脱敏与 canary；keys 扫描测试；`harness-secret` 规则 | S-05/S-09/安全测试 |
| RISK-09 | 精简证据写入/完成事务/配置锁使首字延迟或 PG IO 回归 | 每调用 evidence INSERT+终态 UPDATE/模型审计可能抵消收益；锁/恢复/对账开销 | 正常 IO 预算（195 次相关 SQL 理想 2,535→780 仅估算）；renew 零 PG IO；完成证据+模型审计同事务；证据最小字段/主键/两 partial 索引；配置锁仅跨有界 Redis RPC；SWEEP 无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG/批量；完整分项与总 IO/延迟硬门禁，退化必须修复否则不完成 | B-02/B-03/B-06 |

#### 安全性设计

| 指标ID | 验收标准 | 实现方案 |
|---|---|---|
| NFR-ARCH-01/secret | Redis 控制值/key 不含 api_key、token、Cookie、base64 凭据、消息正文；日志/审计沿用脱敏；跨租户 footer 隔离 | `model_control` 合同只定义非密字段；`ModelConfigReader` 只读非密元信息/摘要派生 key_resource_id（不写指纹/明文）；凭据解析仍经受信 API-09 内存；`audit_writer.redact_sensitive/redact_text` 与 secret canary 测试；Redis key 扫描测试；日志只记 code/状态/计数，不记 key/user 正文 |
| NFR-REL-01/权限 | 内部容量 API 仍要求 `X-Internal-Service`；Task 归属/actor 复核不绕过；Redis 控制 key 不可被任意租户访问 | 保留 `require_internal_service`/`X-Actor-User-Id` 校验；reserve 时 PG 复核 task actor/tenant/current target；Redis lease 写 owner/actor/task id；renew/settle Lua 校验 tenant slot+epoch/owner/actor；Console drain 读取同租户索引；失败 fail-closed；不将内部 token 写日志/Redis |

#### 可观测性设计

| 场景 | 实现方案 |
|---|---|
| 模型控制/证据/恢复/对账指标 | 复用 model_capacity_total/model_settlement_total/model_call_seconds/model_lease_lost_total；新增低基数 model_control_errors_total、model_control_state{state}、model_control_recovery_seconds、model_control_recovery_fenced_wait_seconds、model_control_recovery_seeded{kind}、model_call_evidence_write_failures_total、model_call_evidence_finalize_failures_total、model_call_evidence_rejected_total{reason}、model_control_evidence_reconciled_total{source_kind}、model_control_unknown_sweep_batches、model_control_unknown_lease_age（不释放依据）、model_control_missing_evidence_recovery_total、model_draft_occupancy_busy_total；不把 UUID/租户进 label |
| PG IO / 事务 | 保留 db_statements_total/db_transactions_total/db_commit_seconds/db_pool_checkout；基线脚本输出 JSON 可对比；生产 PG15.5 无 pg_stat_statements/pg_stat_io 用 pg_stat_database/user_tables/user_indexes/wal/activity/log_min_duration_statement；本地/staging 用 pg_stat_statements+EXPLAIN(ANALYZE,BUFFERS)；监控 temp_bytes、审计表与 evidence 表 INSERT/UPDATE/清理 WAL/索引体积/HOT 比率；原始数据与分项成本完整归档；不无策略删除审计 |
| Redis | INFO stats/commandstats/latencystats/CPU/内存、volatile-lfu、无 AOF、master/replica（208/211 无副本）、key 数、unknown/attempt/settled tombstone/旧 gen；完整 RESERVE/RENEW/SETTLE P50/P95/P99（含 INFO server）与每调用往返分布（内部 1 Lua、API ≤2 RTT、sweep/恢复批量）、同租户最热 master/每 master 分布、AUTO_RECOVERING/READY、恢复栅栏等待/两 PG 读取集合种子分类、UNKNOWN/SETTLED/reservation/evidence 稳态内存（SETTLED≈完成率×保留时间）、sweep unknown 轮转批/证据对账/清理跳过数、OOM/READONLY/CLUSTERDOWN |
| 日志 | 结构化既有风格；loop leader 切换、模型控制恢复开始/栅栏等待/完成/失败/三分类（两 PG 读取集合）种子计数、run_id 变化、lease lost、renew 安全期限停手、sweep/证据对账/清理、配置锁/既有排空范围、Draft 占用 busy/完整期限超时、Snapshot 共享冲突/物理清理/引用保护、管理结算先授权/结果审计重试、迁移步骤/失败；不记录模型凭据/正文；trace/run id 可日志关联不作为指标 label |
| 快照共享 | 记录 duplicate ratio / reused / conflict / cleanup skipped_by_reference 指标与日志；迁移预检测试输出；`runtime_snapshot` 行数/TOAST/内容哈希重复率纳入生产只读探针（`build/PG-ENVIRONMENT.md`） |
| 审计/批处理 | `audit_write_failures_total`、AuditBatcher 队列长度/flush 延迟、坏行回退次数、EventBatcher 组大小/flush 延迟、产物冲突复用次数、`_tail_stop`/取消批量查询次数/延迟；日志记录坏行 id/错误类型（不记正文/凭据），坏行显式告警 |
| 性能硬门禁 | 每次实施完成后同环境重复 A/B 报告归档（PG 逻辑/物理 IO、Runtime 指标、Redis 完整脚本 P50/P95/P99 与最热 master、400/600/800、单 Run/50×50/真实长 Draft/Egress+产物/空闲/PG 断连/Redis 故障）；成功率/吞吐/关键延迟任一退化或可重复退化列出根因/修复证据，未通过不得完成 TASK |
| 基线/A-B | 使用 `.code-flow/tasks/.../baseline/run_profile_baseline.py`；本地/CI Redis 已统一 6.2.20（历史 7.4 仅参考，最终 6.2.20 补齐对照）；生产 Redis/PG 记录见 build 文档；**性能硬门禁原则**：同环境重复 A/B，原始数据/分项完整呈现，单位成功请求 PG 总 IO 必须下降，主要场景吞吐/成功率/关键延迟无重复退化，近零/噪声项单独解释，必要 evidence/锁分项局部上升计入总成本不机械判失败，低/高并发预算分别解释，Redis 故障与正常性能分开评价；证据 INSERT/UPDATE/清理周期 WAL/索引体积/HOT 单独测量 |

## 4. 部署与运维

### 4.1 部署架构

| 环境 | 配置/实例 | 用途 |
|---|---|---|
| dev / acceptance | 隔离四单元栈（Console/Runtime/Worker/Gateway 各 1 实例）+ 空迁移库 + 隔离 Redis 号位；本地/CI Redis 统一 `redis:6.2.20`（3M3R cluster 与 standalone），CI PostgreSQL 统一 `postgres:15.5`（本地共享 PG 为 15.18，需精确计划复现时另用独立 15.5 容器）；测试可注入故障代理 | 集成/契约/迁移/基线脚本；与生产同 minor/patch 版本，不把本地数字当生产容量 |
| prod | Runtime 8 Pod × 1 进程、Console 1 Pod × 4 worker、Worker 4 Pod、Gateway 2 Pod；PG 实测 15.5 主库+streaming/quorum standby（`max_connections=2000`、`shared_buffers≈409MB`、`work_mem=4MB`、`no pg_stat_statements/pg_stat_io`、`idle_in_transaction_session_timeout=0`、生产迁移版本 0067）；Redis 实测 6.2.20 Cluster **4 master + 2 replica**（208/211 无 replica，`volatile-lfu`，无 AOF，`min-replicas-to-write=0`，各节点 `maxmemory≈2.79GB`，配置/拓扑不可改） | 目标部署；应用配置 ConfigMap/Secret；不新增 Redis 服务端配置要求；滚动升级前按 §4.2 排空；0067 需先纳入 0068/0069 |

### 4.2 发布与回滚

**发布阶段**

| 阶段 | 范围 | 进入条件 | 退出条件 | 回滚条件 |
|---|---|---|---|---|
| 0 预检/备份 | 生产配置/拓扑/旧控制表/Redis 只读探针；PG 只读探针（版本/表/索引/快照重复率/0067）；确认快照去重/证据表/索引/草稿占用字段迁移预检与 0068/0069 顺序；**维护通告：窗口内暂停新会话/任务，升级后通过 `/new` 开新会话**；性能基线环境就绪 | 维护窗口批准；旧镜像 tag/DB 完整备份；排空流程/无副本 HA 边界/无 AOF 风险接受 | 预检/备份/快照内容一致性通过；通告发送；性能门禁方案确认 | 任一失败中止 |
| 1 排空 | 维护通告（含 `/new`）后停止/排空新 Run/Task；等待在途 Run/Task/模型调用结束或取消；记录/备份旧模型控制/审计；确认无 ACTIVE/UNKNOWN 在途 | 旧服务运行不接受新工作（用户按通告等待或升级后 `/new`） | 无在途调用/Run/Task；旧审计/备份完成 | 取消排空恢复旧版本原状 |
| 2 迁移 | 备份后执行 DDL/数据迁移：0068/0069 纳入顺序；新增精简 `runtime.model_call_evidence`（PK=call_attempt_id、open/settled_retention 索引；不建 lease_until/重复 reservation/无效全状态 partial）；`control.skill_draft` 专用测试占用字段；HOT running 索引/fillfactor/删旧 lease/update_time 索引；删 last_checkpoint_id；Snapshot 全列预检→规范行→三类引用重指向→删重复→去 run_id/建 partial unique→删冗余 hash 索引；补 §3.5 partial/表达式/artifact 索引；删旧模型三张 live 表；迁移可预检/分步/失败停止/重跑 | 排空完成无活跃执行；写入停止；快照内容预检通过 | migration head；preflight schema/索引/引用/evidence/Draft 字段通过；1,649→112/引用重指向校验 | 迁移失败恢复备份或回滚迁移前；修脚本重跑 |
| 3 切换 | 简单部署新版本；Redis 控制面空状态启动，leader 无证据时自动初始化 READY（维护窗已排空；运行期丢失从证据三分类（两 PG 读取集合）自动重建）；健康/就绪验证旧表不可用、控制面 READY；启动性能硬门禁采集 | 迁移完成、控制合同版本就绪 | 单 Run/50×50 冒烟；控制面 READY；无旧三表依赖 | 恢复 PG 备份+上一版本镜像；重新排空停止新版本；记录窗口风险 |
| 4 观察 | 逐步恢复流量；升级后通知用户 `/new` 新会话；抽查历史会话/消息/审计/产物按权限可查可重放；监控 PG IO/事务、Redis 命令/CPU/完整脚本延迟/往返预算、控制态/恢复栅栏/自动重建/证据对账/UNKNOWN/leader/wake、SSE/工具成功率；**完成 NFR-PERF-01 强制性能门禁（原始数据+分项、单位成功请求总 IO 下降、吞吐/成功率/关键延迟无重复退化，Redis 故障与正常性能分开）并归档，退化修复后才可完成** | 冒烟通过 | 观察窗无异常/SLO 不退化；用户新会话/历史正确；性能门禁通过 | 触发阈值回滚：停机→恢复备份→旧镜像 |

**回滚步骤**：①停止新版本流量/服务；②恢复排空/迁移前数据库备份（保留备份点之前的旧 live/audit）；③恢复上一版本镜像/配置（旧 schema）；④验证旧控制表/接口可用；⑤记录迁移后新写入窗口（维护窗口内应无用户业务写入，若存在按备份 RPO 记录并告警）。Redis 控制面新 key 不删也可带新版本 generation 区分；回滚后旧版本不读它们。**无 PG↔Redis 双写、无在线兼容回滚**；维护窗口内完成切换。

### 4.3 监控告警

| 指标 | 观察/告警 | 处置 |
|---|---|---|
| PG 统计/db counters（生产无 `pg_stat_statements`/`pg_stat_io`） | 生产无 `pg_stat_statements`：用 `pg_stat_database`（xact_commit/rollback、blks、temp_bytes）、`pg_stat_user_tables`（seq_scan/seq_rows/n_tup_hot_upd/dead_tup）、`pg_stat_user_indexes`、`pg_stat_wal`、`pg_stat_activity`、慢日志（`log_min_duration_statement=500ms`）与 `/metrics`；业务 SQL/事务/长事务相对基线下降 | 回滚/修复；按基线脚本复测；若发现 `temp_bytes` 持续增长检查 work_mem/排序查询 |
| PG `pg_stat_activity` 长事务/idle-in-tx | 不再出现 Draft 跨 Shell 事务；idle-in-tx/等待连接升高告警；配置行锁等待告警 | 定位；检查 Console draft 占用/workspace/配置锁超时 |
| Redis 命令/CPU/内存/完整脚本延迟 | ops/秒、CPU、内存/`maxmemory_policy`（volatile-lfu）、无 AOF 告警、master/replica（208/211 无副本）、RESERVE/RENEW/SETTLE P50/P95/P99、同租户最热 master CPU/Lua 延迟、每 master 分布、`INFO server/run_id` 变更、`AUTO_RECOVERING`/READY、恢复次数/时长/种子数、`meta`/unknown/tombstone/旧 gen/稳态内存、OOM/READONLY/CLUSTERDOWN | 控制面错误/恢复/UNKNOWN 积压告警；容量不足/淘汰告警；禁止自动/人工静默释放未确认占用；无副本按控制面不可用+自动重建 |
| 控制面状态/证据/恢复 | `model_control_state`、`CONTROL_RECOVERING`、`UNKNOWN_BACKLOG`、lease lost、sweep 延迟、证据写/终态补全失败、恢复时长/种子数、Draft 占用 busy/配置排空冲突 | 恢复失败/长时间 AUTO_RECOVERING/证据失败告警并自动重试；不要求用户找运维；观测用户继续对话/新任务成功率 |
| 协调/唤醒 | leader lease 获取失败/切换、wake hint 发布失败/延迟、PG 慢兜底延迟、SSE 追尾 lag | 检查 Redis 可用性/网络；必要时临时退回本地轮询配置（不影响正确性） |

### 4.4 数据迁移

| 阶段 | 操作 | 验证方法 |
|---|---|---|
| 预检 | 只读探针旧表/活动 lease/长事务/索引冲突；Redis 版本/4M2R/ACL/显式 KEYS 槽/EVAL/EVALSHA/SCRIPT LOAD/Lua TIME/INFO run_id；PG 快照重复率/内容一致性；0067→0069→0070（合并迁移）顺序；备份 LSN/旧镜像；证据表/索引/草稿占用字段迁移预检 | 探针归档 build/+备份校验；S-06/B-04 |
| 排空 | 停止新受理/调度或维护模式；等待在途 Run/Task/模型调用结束；取消/收口未完成执行；导出/保留旧 `model_invocation_audit`/业务事实备份 | `pg_stat_activity` 无活跃执行；无 ACTIVE lease；`S-06` |
| 迁移 | 0067+0068/0069+新 Alembic：新增精简 runtime.model_call_evidence（PK=call_attempt_id；open partial(tenant_id,id) WHERE state IN (ACTIVE,UNKNOWN)；settled_retention partial(tenant_id,retention_until,id) WHERE state=SETTLED；不建 lease_until/重复 reservation/无效全状态 partial）；control.skill_draft 专用占用字段（不 bump revision）；不建 Run/Task 窄租约表，running partial+fillfactor；删 last_checkpoint_id/无用索引；Snapshot 全列预检→规范行→三类引用重指向/引用锁→删重复行→去 run_id/建 partial unique→删冗余 hash 索引；补 §3.5 partial/表达式/artifact 索引（大表 CONCURRENTLY）；删旧模型三张 live 表；保留备份/旧审计；可预检/失败停止/重跑 | 迁移测试+真实 PG 空库/旧 schema 测试：快照重复/哈希冲突/引用锁/行数重指向/artifact 冲突/证据表索引/Draft 占用/长事务回归；S-06/S-09/B-04 |
| 启动 | 部署新版本；控制面空状态 leader 无在途证据自动初始化 READY（维护窗已排空；运行期丢失三分类（两 PG 读取集合）自动重建）；旧模型表不存在/审计仍在；升级后 `/new` 新会话、历史可查 | 冒烟+`/new` 用户验证+性能门禁采集；S-01/S-02/S-06/B-05/B-06 |
| 回滚 | 停新版本→恢复备份→上一版本镜像/旧 schema；Redis key 命名空间版本化不冲突；记录维护窗内新写入 RPO | 回滚演练 `S-06`、备份恢复验证 |

## 5. 风险与依赖

### 5.1 项目依赖

| 依赖模块/团队 | 依赖内容 | 状态 | 风险等级 |
|---|---|---|---|
| 平台/运维 | 生产 Redis 已实测：6.2.20 Cluster 4M2R（208/211 无 replica）、`volatile-lfu`、无 AOF、`min-replicas-to-write=0`、配置/拓扑不可改；ACL 全通过（含 `+info`）；提供 staging/故障注入环境（含无副本节点/主从切换） | 已确认；运维需确认无副本 HA 边界/无 AOF 风险承担与维护窗口/RPO | 高（阻塞生产上线验收的外部风险仍需签署） |
| Console/Worker/Runtime | 同版本发布 API-17/29 与内部读写路径；排空流程/维护窗口 | 设计待评审 | 中 |
| 数据库迁移/发布 | 备份/回滚 runbook、在线索引/删表窗口、Redis 脚本预检 | 待计划 | 中 |
| 既有容量验收 | 400/600/800 profile 与基线脚本适配新 Redis/PG 指标 | 基线脚本已具备 PG/Redis/磁盘观测，容量 profile 复跑待实现 | 中 |

### 5.2 风险识别

| 风险ID | 类型 | 描述 | 概率 | 影响 | 应对措施 | 验证场景 |
|---|---|---|---|---|---|---|
| RISK-P-01 | Redis 运维/一致性 | 生产 4M2R（208/211 无副本）、volatile-lfu、无 AOF、配置不可改：切主/重启可能丢控制态/部分 shard 不可用；自动恢复漏在途/错误恢复已续租长调用/完成证据永久占用 | 中 | 高 | Lua run_id 守卫+AUTO_RECOVERING；leader PG 配置行 `FOR UPDATE` 恢复栅栏等待在途 reserve 事务结束并一致快照三分类（两 PG 读取集合）重建（初始 lease 有效 ACTIVE、过期 UNKNOWN、dispatch 重置、replay SETTLED 紧凑标记）；完成证据 PG 先提交/sweep 对账；无 TTL 清空/无人工 reset；208/211 无副本控制面不可用并自动重建；监控 OOM/evict/恢复栅栏/三分类（两 PG 读取集合）种子 | S-03/S-04/E-05/E-06/E-07/E-08/E-09/B-01/B-05 |
| RISK-P-02 | 行为语义/协议适配 | 选择/窗口/恢复栅栏三分类（两 PG 读取集合）/续租语义/显式 KEYS routing/配置锁/排空范围易偏移 | 中 | 中高 | 真实 Redis/PG 状态机矩阵；属性/并发覆盖上限、幂等、窗口、Task actor、恢复栅栏/在途 reserve 阻塞、初始租约过期、完成顺序/对账、显式 KEYS/routing RTT、requires_drain 差异化；对照基线 | S-02/S-05/E-01/E-05/E-06/E-07/E-08/E-09/E-11/B-01/B-02 |
| RISK-P-03 | 迁移/发布 | 删表/HOT/共享快照/artifact 唯一索引/精简 evidence 表/Draft 字段需排空；0067 落后；快照引用误删；维护通告与 `/new` | 中 | 高 | 分阶段迁移/备份/启动 preflight；快照全列预检+含软删引用保护+物理删除；artifact 冲突回读；证据/Draft 迁移测试；维护通告+`/new`；回滚演练；不混跑新旧版本 | S-06/S-09/B-04/B-05/B-06 |
| RISK-P-04 | 性能回归 | Redis 完整脚本/evidence 写入/完成事务/配置锁/事件组/AuditBatcher/快照/单租户热 master/临时文件；必要证据分项局部上升误判或掩盖退化 | 中 | 中 | **NFR-PERF-01 强制门禁（修订原则）**：同环境重复 A/B，原始数据/分项完整呈现，单位成功请求 PG 总 IO 下降，主要场景吞吐/成功率/关键延迟无重复退化；近零/噪声解释、必要 evidence/锁分项局部上升计入总成本不机械判失败、低/高并发预算分别解释、Redis 故障与正常性能分开；证据 INSERT/UPDATE/清理 WAL/索引体积/HOT；禁止少审计/事件/功能/并发掩盖 | B-02/B-03/B-06 |
| RISK-P-05 | 长事务/资源清理/审计丢失 | Draft/workspace 占用期限不足、leader 切换、UNKNOWN/tombstone/证据残留、管理结算审计丢失、审计与事件事务冲突 | 中 | 中 | Draft 完整绝对操作期限+启动前剩余检查+超时停止+短事务过期回收；workspace TTL/维护；UNKNOWN 上限+API-30 先授权审计+幂等结果审计；settled:index/unknown:index/bounded SCAN/evidence retention_until 清理；AuditBatcher session 归属/不在持锁事务入队；不阻塞成功结果 | S-08/E-03/E-10/E-12/B-01 |

### 5.3 未决问题

| 问题 | 是否阻塞实现 | Owner | 确认方式 |
|---|---|---|---|
| 生产 Redis 无配置修改（4M2R/208、211 无副本、`volatile-lfu`、无 AOF）下，运维是否接受无副本 shard 故障不可用边界、自动证据重建/恢复栅栏语义、OOM fail-closed 与维护窗口/RPO | **是（外部门槛：阻塞生产上线验收，不阻塞本地/设计实现）** | 平台/运维 + 产品负责人 | 探针确认拓扑/ACL/TIME/INFO；需运维签署边界/窗口；staging 6.2.20 Cluster 故障注入与恢复栅栏/三分类（两 PG 读取集合）演练 |
| 生产 PG 15.5 无 `pg_stat_statements`/`pg_stat_io` 且 `track_io_timing=off`，验收只能依赖 `pg_stat_database/user_tables/user_indexes/wal/activity`、慢日志与本地/staging EXPLAIN 的替代口径是否接受 | 否（设计验收已适配） | 性能/测试负责人 | 设计 §2.5.3/§3.7/§4.3 已改为替代口径；如 DBA 另行启用 preload 再补采 |
| `RuntimeSnapshot` 共享迁移的 `snapshot/harness-snapshot.md` 保留语义修订（从“随 Execution 释放”改为共享内容行引用保护/最后引用释放） | 否（实现前写 Spec Delta） | 架构/产品 | S-09/B-04 与迁移预检测试；生产重复率已实测 93.2% |
| 直接升级允许的维护窗口长度与数据库备份/恢复 RPO，排空期间是否允许拒绝新受理/延迟定时任务 | 否（影响发布计划，不改变代码设计） | 产品/运维负责人 | 发布 runbook 评审；S-06/B-04 |
| 单租户 `{tenant_id}` 单 slot 在目标租户数/未来增长下是否可接受，何时按模型/租户拆分 slot | 否（当前 PRD 低流量接受，作为扩展边界记录） | 架构/容量负责人 | 生产压测/QPS 容量评估后复审 |

## 6. 需求追溯矩阵

| 用户故事 | 功能ID | 接口/设计落点 | 场景ID | 测试层级 | 执行方式 | 负责 TASK | 状态 |
|---|---|---|---|---|---|---|---|
| US-01 | FEAT-01/03/04 | §3.5–3.7、§4.4、§6 Spec matrix | S-01/S-02/S-05/S-07/S-08/S-09/B-02/B-03 | integration / acceptance / manual | 自动集成 + 人工容量/迁移 | 待 plan 拆 TASK | 设计待审 |
| US-02 | FEAT-02 | §3.7 事件/后台/接口 | S-01/S-07/S-10/E-04/B-03 | integration / e2e/manual | 自动集成 + 人工真实栈验收（含 IM 回归） | 待 plan 拆 TASK | 设计待审 |
| US-03 | FEAT-01/05 | §3.4/3.7/4.2/4.4 | S-03/S-04/S-05/S-06/E-01/E-02/E-03/B-01/B-04 | integration / fault-injection / manual | 真实 Redis/PG 故障注入 + 发布回滚演练 | 待 plan 拆 TASK | 设计待审 |

> 每条不变量与失败分支的落点见 §3.4/§3.7 表格；`TASK-*` 由后续 `cf-task:plan` 绑定。

## Spec Compliance Matrix

> 适用 Spec 读取自 `code-flow spec list --json` 与当前路径；本需求需要 Task Spec Delta 修改的规则已在“目标/状态”注明，由各 TASK 编写 Delta，不在设计阶段直接修改 Specs。

| Spec/Rule | 设计影响 | 设计落点 | 验收场景 | 状态/N/A 理由 |
|---|---|---|---|---|
| `model/harness-model#RULE-model-001` | 模型协议/成员/凭据/额度唯一实现语义保留；Redis `ModelControlService`/Lua + 精简 evidence + READ COMMITTED 恢复栅栏/两 PG 读取集合 + PG 终态前置校验；配置实时读 PG+行锁+既有 requires_drain 排空范围 | §3.2/3.4/3.5/3.6 | S-02/S-05/E-01/E-05/E-06/E-07/E-11/B-01 | 需 Spec Delta |
| `model/harness-model` Conventions（429/输出预算/凭据分层） | 保留上游重试/reserved_tokens/凭据分层/密钥只在 PG；旧 `ModelCapacityService` PG 固定锁序/`runtime.model_call_lease` 排空改为 Redis Lua+显式 KEYS/routing+run_id+恢复栅栏三分类（两 PG 读取集合）+完成证据先 PG 后 Redis SETTLE+配置锁与既有 requires_drain 分离+管理结算先授权审计 | §3.1/3.4/3.5/3.7 安全 | S-01/S-02/E-01/E-07/E-11/E-12/B-01 | 需 Spec Delta |
| `time/harness-time#RULE-002` | Run/Task 租约/期限/取消仍用 PG 时间；模型调用实时 lease 窗口/续租/清扫改用 Redis 服务端 TIME，需明确边界与验证 | §3.4/3.5/3.7 | S-02/S-03/E-01 | 需 Spec Delta：补充模型调用实时控制使用 Redis 服务端时间的例外 |
| `time/harness-time#RULE-001` | 不改调度时区/计划规则 | §3.1 | — | confirmed N/A（时间语义不变） |
| `arch/harness-arch#RULE-arch-001` | 四单元边界不变；Redis 控制面为共享基础设施，Worker 不直接写 Runtime 表；Console 排空经 Redis 读 | §3.3/3.6 | S-02/S-05 | applied；需 Spec Delta 补充 Redis 模型控制/leader/wake 架构约定与容量口径 |
| `arch/harness-arch#RULE-001..003` | packages 不依赖 app；Gateway 不持库/Connector SDK 边界不变；本设计不改这些模块 | §3.1 明确不改 | — | confirmed N/A（不改依赖方向）；新增 contracts key 布局遵守 packages 不依赖 app |
| `arch/harness-arch` conventions（架构机检/指标目录/资源边界） | 新指标登记 CATALOG、低基数 label；新增内部设置/模块需架构检查；Runtime/Worker 不新增 Pod 绑定 | §3.7 可观测性/安全/§3.5 | S-07/B-02 | applied（实现时更新 metric CATALOG/架构机检） |
| `persistence/harness-data#RULE-data-001` | 新/改索引、HOT/fillfactor、Snapshot 共享/引用锁/物理删除、artifact 表达式唯一索引、精简 evidence 表（PK=call_attempt_id；open+settled_retention 两 partial 索引；不建 lease_until/重复 reservation/无效全状态 partial）、Draft 专用占用字段遵守 StandardColumnsMixin/partial unique；不建 run/task 窄租约表；删旧三张 live 表+Redis 实时控制例外 | §3.5 | S-06/S-09/B-04/B-06 | 需 Spec Delta |
| `persistence/harness-data#RULE-001` | Runtime 仍持有模型容量/异步操作/收件箱/产物写权；Task Worker 经 API-29/Task 能力，不直写 Runtime 表；无跨 Owner 写 | §3.2/3.3/3.6 | S-02/E-02 | applied（Redis 控制 key 由 Runtime 入口统一访问；Console 只读索引） |
| `persistence/harness-data#RULE-002/003` | 不改变稳定 key/软删/timestamp 语义；新索引/表遵循同一 Base；快照移除 run_id 映射不破坏内容身份，按 `(tenant_id, content_hash) WHERE is_deleted=false` partial unique + 引用保护 | §3.5 | S-09/B-04 | applied（快照共享细则写 Spec Delta） |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 明确“完整内容仍保存、hash 只做共享索引”：同租户 `(tenant_id, content_hash)` 共享不可变完整内容；冲突/损坏逐列校验中止；读路径按 tenant+snapshot_id 校验；保留清理按 Run/Continuation/MemoryJob 引用保护（“随 Execution 释放”改为“最后引用释放”）；生产 93.2% 重复率支持 | §3.4/3.5/3.6 | S-09/S-06/B-04 | 需 Spec Delta：补充共享不可变内容、引用保留/最后引用释放及迁移预检边界 |
| `snapshot/harness-snapshot#RULE-001..011` | 执行恢复/上下文压缩/失败检查点/ToolOperation 语义保持；事件组批提交不延迟边界前持久化；Run/Task 快照冻结仍完整 | §3.1/3.4/3.7 DR-007 | S-01/S-02/E-04 | applied（批处理须保持边界与恢复测试） |
| `worker/harness-worker#RULE-worker-001` | Task/Run 执行权/PG 租约权威不变；模型租约迁 Redis+Task 证据含 actor/owner+恢复栅栏/初始租约语义；API-29 reserve 配置/actor/证据，renew 零 PG、settle PG 条件校验/终态更新先于 Redis；非法 actor/租户/owner/epoch 拒绝且 evidence 不变；Task 软删/终态存量 renew/settle 收口；同步工具不新增 ToolOperation；HPA 每 Pod | §3.1/3.4/3.5/3.7 | S-02/S-07/E-02/E-09/E-10 | 需 Spec Delta |
| `worker/harness-worker#RULE-001..016` | 任务/投递/交互/等待/重试语义不变；Task 事件/checkpoint 批化不改变锁内栅栏/业务结论/投递分离 | §3.1/3.4/3.7 | S-02/E-02 | applied |
| `test/harness-test#RULE-test-001` | 模型控制验收从旧 PG live 表迁真实 Redis 6.2.20 Cluster（显式 KEYS/routing RTT 预算、无 WAIT、run_id、READ COMMITTED 恢复栅栏/两 PG 读取集合/初始租约/完成前置校验/UNKNOWN 轮转对账/缺失证据预占恢复/证据清理）+PG 配置/证据/审计；生产 PG15.5 替代统计；性能强制门禁修订原则（单位成功请求总 IO 降、吞吐/成功率/关键延迟无退化、原始数据/分项完整、正常 IO 预算、近零/噪声解释、Redis 故障与正常性能分开）；Snapshot/Draft/AuditBatcher/管理审计测试；浏览器场景保留 | §2.5.4/§3.7/§4.3 + scenarios | 全部 S/E/B | 需 Spec Delta |
| `secret/harness-secret#RULE-secret-001/001/002/003` | Redis 控制面不得含密钥/凭据/cookie/正文；日志/审计脱敏边界不变；凭据解析仍 API-09；新增 key/测试做 canary/扫描 | §3.5/3.7 安全 | S-05/S-09/E-01 | applied（Spec Delta 补充 Redis 控制值禁密约定） |
| `api/harness-api#RULE-api-002` | 既有内部 API 幂等/封套不回退；模型控制 attempt 幂等为内部合同，不新增公开 API；新错误映射走现有错误码/消息目录 | §3.6/3.7 | S-05/E-01 | applied（若新增错误码需同步 api-messages/i18n 并写 Delta） |
| `harness-auth#RULE-auth-001/004` | 模型管理 Console 权限/租户隔离不变；排空检查按当前管理员租户；Redis 访问受信服务身份 | §3.6/3.7 安全 | S-05 | applied |
| `im/harness-im#RULE-im-001..023` | **不改 IM 网关/Connector/im-core、通道适配、入站去重、企微流式/交付/通知协议与其 key 布局**；共享 Run 事件/租约/取消/任务/消息投递泵只改持久写入/唤醒调度、不改渠道语义；**企微 + WebChat 必做回归，MSSWWeb 等外部入口不单独人工回归** | §2.4/§3.1/§3.7 + S-10 | S-10/S-07/E-04 | confirmed N/A（IM 协议/规则不变；共享路径回归保护，新增 DR-010） |
| `harness-platform-project-platform#RULE-platform-001` | 平台会话 Redis 现有 Lua/session key 布局不改；模型控制 key 与之隔离但遵守 `{tenant}` tag 规范 | §3.5 | — | applied / 不改该模块 |
| `worker/harness-worker#RULE-worker-001`（事件/队列）与 `arch` 指标规则 | 新 leader/wake 指标入 catalog，label 低基数；DB 指标继续 | §3.7 可观测 | S-07/B-03 | applied |

## 附录：术语表

| 术语 | 定义 |
|---|---|
| Lease/ACTIVE/UNKNOWN/SETTLED | 单次模型调用 attempt 的容量租约状态：ACTIVE 有效占用；UNKNOWN 保留占用不能释放；SETTLED 已按证据结算/幂等终态 |
| Key / Quota Group | 物理凭据计量身份（`key_resource_id`）与共享账号额度组（`quota_group_id`） |
| Dispatch epoch/policy_hash | 冻结调度策略版本与共享 epoch 归一，用于跨实例轮转公平 |
| Leader lease | Redis 单 key owner token/TTL，保证维护循环同时只有一个执行者 |
| Wakeup hint | Redis 有界提示（非事实），提交后唤醒领取/追尾/取消；丢失由 PG 慢兜底恢复 |
| 直接升级 | 排空旧在执行后一次切换 schema/镜像，不保留双写/双读/兼容分支；回滚走备份+上一版本镜像 |
| Snapshot content_hash | 冻结快照完整内容的规范哈希，用作租户内 `(tenant_id, content_hash)` 不可变内容共享唯一索引，不替代内容本体；全字段覆盖，冲突逐列校验 |
| Control run_id / gen / AUTO_RECOVERING | Redis `INFO server` run_id 写入 meta.server_run_id；节点重启/切主/slot 迁移/控制态丢失导致不一致时递增 gen 并进入 AUTO_RECOVERING；leader 在 PG 配置行恢复栅栏下等待在途 reserve 事务结束、一致快照三分类（两 PG 读取集合）重建并切 READY；不 TTL 清空、无需人工 reset |
| ModelCallEvidence | PG `runtime.model_call_evidence` 最小持久执行证据：每 attempt 在返回 allocation/发送上游前提交身份/资源/reserved_tokens/time/deadline，结算幂等补全终态/用量；控制态丢失自动重建容量/窗口/UNKNOWN/租约的依据 |
| Auto recovery / AUTO_RECOVERING | Redis `run_id` 变化/控制态丢失后控制面进入的可重试状态；leader 用 READ COMMITTED 配置行 `FOR UPDATE` 栅栏等待在途 reserve 事务，再以新 SQL 语句读取两 PG 集合（open + SETTLED retention_until>now UNION ALL，逻辑分窗口/重放）重建并原子切 READY；仅初始 lease_until 有效恢复 ACTIVE，过期 UNKNOWN，dispatch 重置；不 TTL 清空、无需人工 reset |
| Draft PG occupancy | Console `control.skill_draft` 的测试占用短事务（acquire/release/delete/archive 同行锁），取代跨 Shell PG 事务/Redis draft lease，与 Console 删除共享权威边界 |
| Recovery fence | leader 在自动重建前对租户容量相关 PG 配置行按全局顺序 `FOR UPDATE`，等待所有持 `FOR SHARE` 的在途 reserve 短事务提交/回滚后读取一致证据快照的栅栏；AUTO_RECOVERING 期间新 reserve 不成功/不写证据，READY 后新 reserve 由 Lua 原子计数；无新增持久队列 |
| READ COMMITTED recovery snapshot | 恢复事务使用 READ COMMITTED；第一 SQL 取配置行 `FOR UPDATE` 栅栏，第二 SQL（不同语句，禁 REPEATABLE READ 提前快照/同语句 CTE）在同一语句快照读取两 PG 读取集合；锁等待期间已提交的 reserve 证据必须可见；释放 PG 锁后才分批种子 Redis |
| Two PG read sets | 逻辑三分类由两个 PG 读取集合以一条 UNION ALL 获取：A open(ACTIVE/UNKNOWN)，B SETTLED AND retention_until>now；B 内存分窗口影响/仅重放；复用 open(tenant,id) 与 settled_retention(tenant,retention_until,id) partial 索引，无额外 issued_at 索引/不重复窗口扫描 |
| PG terminal precondition / UNKNOWN sweep / missing-evidence orphan | PG evidence 终态提交前校验 tenant/attempt/owner/actor/epoch/state/证据合法与矛盾冲突（条件 UPDATE/RETURNING，同结果幂等不同结果拒绝）；NOT_SENT 仅 ACTIVE+可信未派发，PG UNKNOWN 先于 Redis UNKNOWN；SWEEP 合并过期 ACTIVE 与 unknown:index 轮转 UNKNOWN 批量查 PG 终态证据对账（无过期 ACTIVE 且无待核对 UNKNOWN 时不查 PG、未完成不重复 UPDATE、不按年龄释放、evidence 清理不早于必要核对） |
| Completion order | 模型真实结果先在 PG 短事务补全 evidence 终态/用量+模型审计/完成边界事实并 COMMIT，再 Redis SETTLE 幂等；PG 失败保守保留；Redis 失败由 caller/sweep 按 PG 终态证据对账释放；状态单调不可逆 |
| Reservation routing / Redis RTT budget | reservation:<id> 存最小 routing identity，API-17/29 renew/settle 先读取一次映射再调用主要 Lua（≤2 Redis RTT）；内部 allocation 上下文直接 1 次主要 Lua；sweep/recovery 批量读写不逐 attempt 网络调用；Lua 仍校验真实 lease |
| Requires-drain separation | 配置行锁串行覆盖所有影响 reserve 的变更，但仅既有 `requires_drain` 规则（降并发/收紧 RPM/TPM/换额度归属/provider/endpoint）要求排空；扩容/同目标密钥轮换/紧急停用不阻塞在途，保持既有正常业务语义 |
