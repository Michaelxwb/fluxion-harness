# 当前基线：单 Run 形态隔离栈实测（2026-12-16）

- 目的：在改动任何优化代码前，按线上 Run `2adbcc5a-f0ef-450b-ae0e-952ebcf238e4` 的执行形态建立
  可重复 A/B 基线。
- 现场：真实四单元独立栈（Console/Runtime/Worker/Gateway 各 1 实例），独立迁移空库 + 独立 Redis
  号位，走真实 `POST /v1/runs` → Gateway/Console/Runtime/Worker 工具链；模型 HTTP 探针脚本化，
  0ms 延迟；工具命令为 `true`（1 次 draft 写 marker），2 次 SYNC Skill `sleep_sec=0`。
- Profile：194 次主循环模型调用（193 次工具结果续跑 + 最终答）+ 1 次非工具模型调用（实际
  195 次审计）；193 次工具调用 = `read_skill_resource` 6 + `search_skill_resource` 10 +
  `skill_draft` 1 + `execute workspace` 80 + `execute draft` 94 + `execute skill` 2。
- 有意不包含：`deliver_artifact` 2 次、240 次外部 egress 审计（Fake 外部平台）、线上 1 次开场
  摘要（实际由另一条非工具调用对齐）、真实长命令耗时（因此无长事务压力）。
- 运行三次：Run `64e9821e-6785-4b57-9ef1-19d4d96b32fd`、`1a69aca4-c494-468d-9ae9-f8ffd8032c22`、
  `b0ac0f77-076f-4d7e-a46e-ff5ca72d20d7`，均 `COMPLETED`。Run 1/2 用于操作量复测；Run 3 在相同
  profile 下补采磁盘与 Redis 指标（操作量一致：commit net 3,311.6、statement net 50,548.3）。

## 实测结果

| 指标 | Run 1 | Run 2 | 备注 |
|---|---:|---:|---|
| 墙钟 | 38.82s | 33.34s | 上游/工具命令≈0，纯服务侧参考；宿主噪声约 ±5s |
| PG `xact_commit` raw / net | 3,467 / 3,304 | 3,445 / 3,305 | 与线上估算“~3,500 提交事务”同量级 |
| PG `xact_rollback` raw | 12,103 | 12,004 | 只读 session 事务，估算文本此前未单独列出 |
| PG `BEGIN` raw | 15,568 | 15,449 | 总事务量约 1.55 万 |
| SQL 调用 raw / net | 52,532 / 50,573 | 52,227 / 50,545 | `pg_stat_statements` calls（含事务控制） |
| 业务 SQL raw / net | 21,396 / 20,949 | 21,319 / 20,937 | 扣除 BEGIN/ROLLBACK/COMMIT |
| `shared_blks_hit` / `_read` net | 1,139,926 / 28 | 1,120,062 / 28 | 几乎全命中共享缓冲，瓶颈在锁/事务/写放大 |
| WAL 估算（语句级） | 3.03MB | 3.03MB | 单 Run 写放大 |
| 事件总数 | 1,131 | 1,131 | 线上导出 1,171（不含 delta） |
| `CONTEXT_COMPACTED` | 155 | 155 | 线上 194 |
| `model_invocation_audit` / `tool_call_audit` | 195 / 193 | 195 / 193 | 审计逐条提交路径印证 |
| Runtime event persist | 968 次 / 16.70s | 968 次 / 15.59s | 平均 ~17ms/批，占服务侧墙钟约 45% |
| Runtime checkpoint | 194 次 / 1.56s | 194 次 / 1.40s | 每回合 |
| Runtime model call `total` | 195 次 / 6.74s | 195 次 / 5.33s | 其中 upstream 2.42s / 1.89s |
| connection pool checkout / commit | 7,462 / 3,134 | 7,420 / 3,122 | 连接未被等满，短事务数大 |
| 活跃连接 / idle-in-tx 峰值 | 1 / 2 | 1 / 3 | 单实例本地栈 |
| 最长事务年龄 | 0.060s | 0.037s | draft `guard` 仅包住 `true`；长命令才体现 751s 级别 |

## 操作量结构（pg_stat_statements Top，Run 2 net（去 10s 空闲背景））

- 事件写路径：`canonical_event` INSERT 1,131；事件 batch 968；每批固定 5 个源读取/锁/更新：
  `run_record FOR UPDATE` 968、`conversation FOR UPDATE` 968、`run_continuation FOR UPDATE` 968、
  `conversation UPDATE last_seq` 968、`run_submission FOR KEY SHARE` 972；事件水位/翻页
  SELECT 1,938（tail 读取），事件 INSERT WAL 1.17MB。
- 模型控制面：195 次调用；`model_call_lease` 相关查询 1,365（INSERT/UPDATE 各 195、SELECT 多份）、
  `model_capacity` 相关 975（INSERT 390、两次 UPDATE 各 195 等）、`model_invocation_audit` 195、
  `model_dispatch_state`/配置读取各 195。
- 工具/工作区：`task.workspace` 相关 1,678（workspace lease 176 组 × 9 条 + 配额刷新 UPDATE 270）、
  `tool_call_audit` 193、checkpoint 196、draft `skill_draft` 95 + advisory lock 94。
- 回写/事务控制：`COMMIT` 3,324、`ROLLBACK` 11,480、`BEGIN` 14,804 net（raw 依次为
  3,467 / 12,004 / 15,449）。
- 迟到/后台轮询（非 Run 主路径）：`runtime.message_delivery`、`tool_control_outbox`、
  `tool_result_inbox`、`task.runtime_result_outbox` 等各 ~40 次；`statement_timestamp` 1,391。

## 结论

1. 当前单 Run 形态下 **提交事务 ~3,305** 与精确估算一致，但 **总 PG 事务 ~15.5k（含只读回滚）**、
   **总 SQL 调用 ~52k（业务 SQL ~21k）** 比此前“~3,500 事务 / ~15,000 SQL”的口径明显更大，后续
   验收必须同时报告 commits、全部 BEGIN/ROLLBACK 与业务 SQL，避免只降 commit 数掩盖只读事务放大。
2. 零模型/零工具延迟下，**事件持久化 968 批 / ~16s（约占服务侧墙钟 47%）** 是第一大固定开销；
   模型控制面与 turn/checkpoint 分列其后。优化后在同一脚本下应看到事件批次数、事务控制数与
   业务 SQL 同时大幅下降。
3. 当前基线工具命令太短，最长事务仅 37–60ms；生产长事务风险由线上样例（94 次 draft guard
   合计 751s）证明，基线 A/B 用操作量对比即可，若要复验“无长事务”可另加一条 `sleep` 控件的
   Tier 2 或专项脚本。

## 磁盘与 Redis 补采（Run 3，wall 33.0s）

### PG 磁盘/IO

- PG 统计净增量：`blks_read` **258**、`blks_hit` **1,091,730**、`temp_bytes` 0、
  `blk_read_time` **0.44ms**、`blk_write_time` 0（本地 buffer 命中极高）。
- WAL：`wal_bytes` **3.06MB**、`wal_records` **26,127**、`wal_write` 与 `wal_sync` 各 **3,006**
  （33s 内约 **91 次 WAL 写/同步每秒**）；`wal_fpi` 0；Run 期间无 checkpoint（bgwriter
  `checkpoints_*` 0，`buffers_alloc` 325）。
- PG 容器 `cgroup io.stat`（整容器、含 Run 外）：Run 窗口 `rbytes` **9.55MB**，`wbytes` 0
  （OrbStack 下 host bind mount 的写不计入容器 cgroup，不能当物理写盘量）；Redis 容器
  `rbytes` **0.55MB**，`wbytes` 0。
- 宿主 `iostat`（macOS 整盘，含同机其它进程，非生产节点）：disk0 空闲窗口均值
  **5.36MB/s / 248 tps**，Run 窗口均值 **13.78MB/s / 1,864 tps**，峰值 **76.16MB/s**。
  该口径只能作为本地量级参考；生产 PG/Redis 节点需分别用 node_exporter/iostat 采。

### Redis（本地隔离 Redis 7.4 单节点，独立 DB 号位）

- 配置：`appendonly=yes`、`appendfsync=everysec`、默认 RDB `save`、`maxmemory=0`（本地开发
  配置；生产受管 Redis 配置可能不同）。
- Run 窗口净消耗：**1,059.9 commands**（raw 1,132），其中 `publish` **971**（当前事件流
  SSE hint/唤醒），其余为 `exists` 33、`xautoclaim` 32、`xinfo|groups` 32、`xreadgroup` 2 等。
- Redis CPU：**66.84ms**（user 32.12ms + sys 34.72ms）/ 33s ≈ **0.20% 单核**；网络净输入
  **116KB**、输出 **79KB**；AOF 文件仅在 Run 内增长 **135B**；无 RDB save/AOF rewrite；
  evicted/rejected/sync_full 均 0；隔离 DB 34 keys，`used_memory` 22.5MB（含既有种子状态），
  RSS 31.2MB。
- 延迟（当前已存在的 EVAL/EVALSHA 脚本，来自平台 session 等路径）：
  `EVAL` P50/P99 **44µs / 156.7µs**，`EVALSHA` P50/P99 **22µs / 91.1µs**；`publish` P99 11µs。

### 能承受得住的初步判断

- 当前这条 194 模型 + 193 工具 Run，Redis 自身只消耗约 **32 ops/s 平均值 / 66.8ms CPU /
  135B AOF**，说明当前非模型控制面负载在 2C/4G Redis 上余量很大；2C/4G 主要瓶颈通常是
  单线程命令 CPU，而这个 profile 只用了约 0.2% 单核。
- 优化把模型控制搬进 Redis Lua 后，每条 Run 会新增 reserve/settle/renew 等
  `EVAL/EVALSHA` 命令，按每模型调用 3–5 次粗略估算约新增 **600–1,000 条命令**；相对当前
  约 1,060 条命令是同一量级（且这些 key 是有界 TTL/状态，不是无界写放大）。但生产
  `appendonly` 配置、共享 Redis 的其他租户/功能、以及高并发 Lua CPU/AOF 需要优化后用同一脚本
  复测确认；本地单节点结果不能替代生产压测。
- 备注：本地 PG 是 15，不支持 `pg_stat_io`；以上磁盘指标靠 `pg_stat_database` /
  `pg_stat_wal` / `pg_stat_bgwriter` + 容器 cgroup + 宿主 iostat 组合，生产按版本可加
  `pg_stat_io` 与节点级磁盘采样。

## 复现

```bash
uv run python .code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/run_profile_baseline.py \
  --output .code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/current-baseline.json
```

原始 JSON：`current-baseline.json`（Run 2）、`current-baseline-run1.json`（Run 1）；各单元
`/metrics` 前后快照：`current-baseline.<unit>.metrics_{before,after}.txt`。

脚本会自建/回收独立库与 Redis 号位；跑前按项目纪律停掉 dev 服务，跑完恢复 dev 服务。

## TASK-001 采集口径与基线完整性核验（2026-12-16）

- 原始样本 `current-baseline.json`、`current-baseline-run1.json`、`current-baseline-run2.json` 与各单元 `metrics_{before,after}.txt` 保持原样，未覆盖或重写。
- 现有样本已具备：PG 语句/事务/WAL/块读与命中/临时字节/长事务与活动连接、`pg_stat_statements`、Runtime 指标、PG/Redis 容器 cgroup 与宿主 iostat、Redis 命令/内存/延迟、事件与审计行数。
- 新采集口径增加：`schema_version`、`scenario`、`scenario_mode`、`environment`（PG/Redis 版本）、`stage_breakdown`（按 Runtime metrics stage 分组的 SQL/事务）、`io_summary`（逻辑 IO 字节与物理 IO 可用性/缺失标注）、`evidence_metrics`（新表不存在时显式 `not_applicable`，存在时采集表/索引大小、状态行数与 HOT/语句 WAL）、`redis.control`（按 master 完整脚本 P50/P95/P99、最热 master、稳态内存；本地脚本未提供探针样本时显式 `not_collected`，可由 `--redis-control-metrics` 注入 TASK-018 真实探针结果）。
- 旧原始 JSON 缺少上述新字段；校验器/比较器会对缺失字段显式报错，不静默通过。`evidence_metrics` 实际数据需等迁移建立 `runtime.model_call_evidence` 后由后续任务/最终基线采集补齐；Redis 生产 6.2.20 Cluster 4M2R 指标由 `scripts/probe_runtime_redis_control.py` 与 TASK-018 补采。
- 防覆盖保护：脚本发现输出文件已存在时默认拒绝写入；需要新的采集结果请换输出路径，或明确传入 `--allow-overwrite`。历史本地 Redis 7.4 单节点结果仅作参考，TASK-018 必须使用 6.2.20 同环境真实 A/B 产物。
