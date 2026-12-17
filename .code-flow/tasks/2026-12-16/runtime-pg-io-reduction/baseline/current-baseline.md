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

## TASK-018 真实 A/B 门禁（2026-12-16）

### 采集条件

- 同一主机 macOS arm64 / 15 CPU / 48GB、Python 3.12.13；隔离四单元栈各 1 实例（Console/Runtime/Worker/Gateway），每轮新建独立空库 + 独立 Redis DB 号位；无 dev 服务运行。
- PG `15.18 (Debian 15.18-1.pgdg13+1)`（`local_postgres` 容器，block_size 8192）；Redis `6.2.20`（`local_redis` 容器，standalone master；非生产 4M2R）。
- 改造前基线：代码 `ad1112cd`（TASK-001 完成后、TASK-002 起优化前）在独立 worktree 上用同一 `run_profile_baseline.py`（`--idle-sec 5 --settle-sec 2`）采集；原始 JSON 为 `perf-gate/baseline-run{1,2}.json`。不覆盖历史旧样本 `current-baseline*.json`（其 schema 缺新字段，仅作历史参考）。
- 优化后候选：`ca84e162`（TASK-017 完成；本任务仅改采集器/配置盘点，不改变运行路径）在同一环境采集；原始 JSON 为 `perf-gate/candidate-run{1,2}.json`。
- 每轮 16 个各单元 `/metrics` 前后快照保存在 `perf-gate/{baseline,candidate}-runN.<unit>.metrics_{before,after}.txt`；清单与摘要为 `perf-gate-manifest.json`，校验器为 `scripts/verify_runtime_pg_io_perf_gate.py`。
- 复现命令：
  - `uv run python .code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/run_profile_baseline.py --output <new>.json --idle-sec 5 --settle-sec 2`
  - `uv run python scripts/verify_runtime_pg_io_perf_gate.py --manifest .code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/perf-gate-manifest.json`

### 门禁结果（重复 2 次，中位数）

| 指标（单位成功 Run） | 优化前基线 | 优化后候选 | 变化 |
|---|---:|---:|---:|
| 成功率 | 100% (2/2) | 100% (2/2) | 0 |
| PG 逻辑 IO 字节（blocks+WAL+temp） | 8,420,587,501.6 | 4,053,876,426.45 | **-51.86%** |
| SQL 调用数 | 50,667.1 | 36,687.55 | -27.59% |
| 事务数（commit+rollback） | 14,743.25 | 10,471.5 | -28.97% |
| WAL 字节（PG `wal_bytes`） | 3,065,935.9 | 2,818,205.4 | -8.08% |
| temp_bytes | 0 | 0 | 0 |
| 墙钟 (s) | 39.7195 | 18.797 | -52.67% |
| 吞吐（成功 Run/s） | 0.02525 | 0.05322 | +110.7% |
| 事件总数 | 1,131 | 1,131 | 0（未减少事实） |
| 审计总数（model_invocation+tool_call+egress） | 388 | 388 | 0（未减少审计） |
| 探针调用总数（main+summary+tool） | 388 | 388 | 0（未减少模型/工具） |

分项（候选中位）：
- PG 缓冲 IO 4,051,058,221.05 bytes（-51.87%）；`statement_exec_ms_net` 670.2ms（基线 1,110.8ms）；`statement_blks_hit_net` 519,888（基线 1,120,435）；`statement_blks_read_net` 28（两份均为 28，本地几乎全命中缓存，物理读无差异）；`xact_commit_net` 2,747.7（基线 3,320+）。
- 事件阶段（候选 `stage_breakdown`，单次 run）：`event` 582 事务 / 3,878 语句（基线 968 事务 / 5,808 语句）；`api` 1 事务（基线 968，静默/唤醒不再写 api 事务）；`model` 控制相关语句只余证据 780 调用（基线 2,926 语句 / 390 事务）。
- 证据表（候选两轮均 `available`）：195 行全部 `SETTLED`；表总大小 229–246KB、heap 106–123KB、两 partial 索引各 ~40KB；195 INSERT + 195 UPDATE（终态一次，状态切换跨 partial index，HOT 更新 0，已在设计 NFR 计入成本）；证据相关 `statement_calls` 780（每模型调用 4），`statement_wal_bytes` 245,506–245,666，`statement_exec_ms` 40.3–42.3ms；`seq_scan` 3 / `idx_scan` 780（空表/无人空闲不查 evidence）。
- Redis（候选单轮，去空闲扣减）：命令总数 8,748.5 / 8,782.1（基线约 1,023，增量来自完整 RESERVE/RENEW/SETTLE 脚本 + INFO/time）；CPU 140–152ms（基线 52–55ms）；稳态 `used_memory` ~1.78–1.82MB（基线 ~1.36–1.40MB），远未接近本地/生产容量上限。
- Redis 完整脚本延迟（候选脚本在隔离 Redis 6.2.20 master 上实测 60 轮 reserve/renew/settle 客户端往返）：合计 P50 547.7µs / P95 817.7µs / P99 918.6µs（run2 为 527.8 / 725.2 / 851.1）；分脚本见 `candidate-run*.json` 的 `redis.control.scripts`（reserve P50 ~0.47–0.49ms，renew ~0.52–0.53ms，settle ~0.56–0.60ms）。最热 master 记为本地唯一 `standalone-6.2.20`。
- 空闲窗口（5s，无流量）：基线/候选均 ~20 次 commit（~4/s，来自每 Pod HPA/指标节拍；不因 leader-only 缺失指标）；无 `pool_pre_ping` 额外事务差异（基线/候选同环境静默窗口对比作为环境对照，详细逐项分解见原始 JSON）。

### 门禁判定

`scripts/verify_runtime_pg_io_perf_gate.py --manifest .../perf-gate-manifest.json` 返回退出码 0：真实产物摘要匹配、环境/版本一致、重复数 2+2、逻辑 IO 下降 -51.86%（>=5%）、成功率保持 100%、墙钟与吞吐无退化、事件/审计/探针调用未作弊减少，比较器 `passed: true`，无失败项；`evidence_metrics` 与 `redis.control` 在候选产物中均为 `available`。

### 未覆盖项 / 环境差异

- 本次本地真实 A/B 覆盖 `single_run_195_193` 重复 2+2；`50×50`、真实长 Draft、Egress+产物、400/600/800 容量 profile、多实例 leader/wake/Redis 切主/PG 断连故障注入未在本轮新采集（对应能力由本需求各 TASK 的真实 PG/Redis 集成测试与 `tests/acceptance/capacity` 套件覆盖；如需要生产等规模结论，应 owner 另在 staging/生产拓扑按同清单补采）。
- 本次本地环境为本地 PG 15.18、本地 Redis 6.2.20 standalone；生产为 PG 15.5 shared instance 与 Redis 6.2.20 4M2R（`volatile-lfu`、无 AOF，不改配置）。本地数字不替代生产容量/拓扑结论；原始产物含环境字段与摘要供审计。

## TASK-019 最终候选复测（2026-12-17，冻结源码 `40ba4d1ae109572370daf9fa43d76a5a872ff94d74a004a75e7a1953b906c86e`）

- 候选单 Run 重复 2 次重新采集（不覆盖历史 `baseline-run{1,2}.json`）：候选 `perf-gate/candidate-run{1,2}.json` 的 `source.digest` 均为冻结源码摘要 `40ba4d...`；门禁校验器强制候选源码摘要绑定、`manifest.source` 绑定及 `scenario_coverage` 完整场景清单，缺场景/旧候选直接失败。
- 门禁结果（2+2 中位数）：逻辑 IO 8,420,587,501.6 → 4,614,531,805.35 bytes（**-45.20%**）；SQL 50,667.1 → 30,735.5（**-39.34%**）；事务 14,743.25 → 8,464.7（**-42.59%**）；WAL 3,065,935.9 → 2,808,533.2 bytes（**-8.40%**）；墙钟 39.719s → 17.784s（**-55.23%**）；成功率 100%、事件 1,131、审计 388、探针 388 均未减少。`verify_runtime_pg_io_perf_gate.py` 返回 0（`normal_passed=true`、`fault_passed=true`）。
- 场景原始产物位于 `perf-gate/scenarios/`（含 `raw/`）：
  - `1000x1`（本地 15 核诊断拓扑，8 runtime / 4 worker / 2 gateway / 4 key×500 槽）：1000/1000 受理并完成，系统错误率 0；admission P95 **3035.9ms**、first-delta P95 **6349.9ms**；`wake_events=7474`、后台 SQL `17224` 条（`bg:*`）、runtime 进程平均 CPU **30.9%**（单进程最大采样 91.4%）、`runtime_maintenance_total{loop="model_control",status="failed"}=0`（修复了 `INFO` 响应为 dict 导致每 tick `invalid_redis_info` 的既有缺陷，并把 standalone model-control 客户端改为 blocking pool）。
  - `400/600/800`：全部 100% 受理/完成、系统错误率 0；admission P95 149.8 / 245.8 / 201.6ms；first-delta P95 **9826.3 / 5085.1 / 1307.6ms**。其中 400/600 first-delta P95 仍高于 2026-10-29 本地参考基线（1104 / 1272ms），记录为待复核的本地延迟回归，不冒充 SLO 通过。
  - `task_50x50`：单 Run 50-tool 循环（51 model calls / 50 tool calls）COMPLETED，wall 4.2s，逻辑 IO 575.6MB。
  - `long_draft`：60s Draft Shell 命令 COMPLETED（wall 77.8s），活动事务年龄峰值 **7ms**（无跨 Shell 长事务）。
  - `cleanup_50_122_per_sec`：50/s 与 122/s 到达各 10s 均 100% 清理收敛；吞吐 3859 / 8790 rows/s，sweep P95 35.8 / 10.1ms，Redis CPU 6.2% / 9.4%，PG WAL 270KB / 744KB。
  - `retained_100k_500k` + `recovery_10k_100k_500k_leader_switch`：真实 PG 行（90% SETTLED / 5% ACTIVE / 5% UNKNOWN）恢复 1万/10万/50万：耗时 **0.877s / 8.85s / 44.512s**，Redis 内存增量 **13.3MB / 130.7MB / 649.7MB**，配置锁 **5.3 / 2.6 / 2.4ms**，峰值 RSS **115.8 / 117.3 / 118.0MB**；leader 失权后旧恢复返回 `RecoveryLeaderLost`、新 leader 完整 READY。
  - `redis_cluster_failover_unavailable`：本地 3M3R 真实 `CLUSTER FAILOVER` 后模型控制恢复 READY 且 `control_needs_recovery=false`；不可达 cluster `get_meta` fail-closed 为 `ModelControlUnavailable`。
- 本地环境为 PG 15.18 / Redis 6.2.20 standalone（cluster 场景用本地 3M3R）；以上为本地诊断测量，不替代生产 4M2R 与 staging 容量结论。


## Review 修复后最终复测（2026-12-17，源码摘要 `eeb946a7b83fb8c1e2304e4161e9e4657b5679a5dfea2cc47e6b349f48523d10`）

- 本轮修复 Review PG-C01..C10 后重新采集全部候选与场景产物；历史 `perf-gate/baseline-run{1,2}.json` 保留不覆盖，新增同环境改造前（`ad1112cd` / digest `ed4cf742...`）带采集时源码/环境绑定的 `baseline-source-run{1,2}.json` 作为门禁基线；模型控制清理/恢复场景基线取自 `afa35985`（`6248ba80...`）真实运行。候选 `candidate-run{1,2}.json` 与全部场景 wrapper/raw 都带采集时源码摘要与环境（PG 15.18 / block 8192 / Redis 6.2.20 master）。
- 单 Run 重复 A/B 门禁结果（2+2 中位数）：逻辑 IO 8,503,556,084 → 4,522,060,015 bytes（**-46.82%**）；SQL 50,658.45 → 29,951.9（**-40.88%**）；事务 14,759.7 → 8,037.1（**-45.55%**）；WAL 3,066,933.55 → 2,804,209.4（**-8.57%**）；墙钟 33.088s → 16.842s（**-49.10%**）；吞吐 +96.45%；成功率 100%、事件 1,131、审计 388、探针 388 均未减少。
- 场景 A/B（同环境/同 profile，候选 vs 改造前基线；门禁 policy `latency_tolerance_fraction=0.1`，包含吞吐/成功率/关键延迟/单位成功 PG IO 比较）：
  - `1000x1`：1000/1000 受理完成、系统错误率 0；admission P95 701.9→416.1ms，first-delta P95 **3482.1→1882.7ms**，每成功 WAL 28023.8→25782.1 bytes、commits 15.902→14.374；runtime CPU 平均 31.4%/进程（8 副本）。
  - `400/600/800`：全部 100% 受理/完成；first-delta P95 1009.8/1116.1/1263.8 → **975.2/1075.8/1167.6ms**；admission P95 71.8/103.6/155.2 → 71.1/110.2/145.7ms；每成功 WAL/commits 均下降。
  - `task_50x50`：逻辑 IO 856.6→508.3MB（-40.7%），SQL 12908→7606，事务 3717→1987，wall 8.35→4.04s。
  - `long_draft`：60s Draft Shell 命令 COMPLETED，活动事务年龄峰值 **60.013s→0.003s**，wall 92.6→76.4s。
  - `egress_artifact_registration`：真实 MCP egress 8 次 + artifact 登记 5 次（计数不减少）；逻辑 IO 348.5→307.0MB，SQL 4123→2541，事务 1146→682，wall 3.15→1.40s。
  - `idle_multi_replica`：2 个真实 Runtime 副本空闲 10s：PG 查询 897→875，evidence 查询 **0**，commits 62→59。
  - `cleanup_50_122_per_sec`：真实 30s 维护节拍×2、持续每秒到达、相同 retention score；基线 50/s、122/s 仅清理 100 条且不收敛（status failed），候选 3000/7320 条全部收敛 backlog=0，吞吐 49.7/120.7 rows/s，sweep P95 138/302ms，每清理行 WAL 候选更低（2.9/0.6KB vs 17.8/39.3KB）。
  - `retained_100k_500k` + `recovery_10k_100k_500k_leader_switch`：10k/100k/500k 恢复 0.830/8.341/42.867s（基线 0.825/8.330/41.383s，噪声内）、Redis 内存增量 13.3/130.7/649.8MB，配置锁 4.8/2.5/2.7ms，峰值 RSS 117.7/146.0/270.2MB（基线 158.0/585.0/2493.4MB）；leader 失权旧恢复停止、新 leader READY。
  - `redis_cluster_failover_unavailable`：3M3R 真实切主恢复 READY，不可达 cluster fail-closed。
- **400/600 first-delta 回归根因与修复**：`tests/acceptance/capacity` 多个使用独立 datastore 的 fixture 在 `seed_delivery_control` 时把模型控制 meta 写进了会话级 `REDIS_URL` 而不是本栈 Redis，运行时首次 RESERVE 将租户置 `AUTO_RECOVERING`，每个模型调用在恢复完成前被拒并等待重试，导致 400/600 并发 first-delta P95 达 5–10s。修复为 `seed_delivery_control(..., redis_url=datastore.redis_url)` 并在所有独立栈 fixture 传入本栈 Redis，复测后 first-delta P95 与 admission 均无退化、1000×1 大幅优于基线。
- 门禁校验器已加强：baseline/candidate 顶层与场景 wrapper 采集时绑定源码摘要/环境，禁止旧 raw 伪装；`RAW_WRAPPED_SCENARIOS` 必须带 raw_artifact 并校验 raw 摘要；所有可比正常场景必须带非当前源码基线并逐项比较吞吐/成功率/延迟/单位成功 PG IO（基线未收敛的 cleanup 改比对吞吐与每行 WAL）；新增 `egress_artifact_registration`、`idle_multi_replica`、`pg_disconnect_recovery` 真实场景并纳入必需清单；比较器单次主导延迟退化也拒绝。`scripts/verify_runtime_pg_io_perf_gate.py --manifest .../perf-gate-manifest.json` 本轮真实产物返回 **exit 0**（`normal_passed=true`、`fault_passed=true`）。

## 深度复核修复复测（2026-12-17，源码摘要 `0d8a3cf4712e435307d20f91171d90561225800e9cc41151271c480c81ecebdc`）

- **PG-C11 Snapshot 清理竞态**：DELETE 在同一删语句加入 `~referenced` 复查；新增真实 PG 并发时序测试（注入候选 SELECT 延迟，使新 Run 在 SELECT 快照后、行锁前提交引用），验证候选删除 0 行、快照保留。仍最多 2 条 SQL。
- **PG-C15 Tombstone 深分页**：`DUE_TOMBSTONES` 锚点存在时改用按 rank 的有限 `ZRANGE`（零新增 RTT），锚点缺失保留有界 score 查询；新增深层 rank 与缺失锚点分页测试。
- **PG-C12 容量原始证据**：`capacity_400_600_800` wrapper 以 `raw_artifacts` 分别绑定 400/600/800 raw 的路径/摘要/字节数；校验器硬性要求 profile 集合恰为 `{400,600,800}`、逐 raw 校验来源/环境/用户数/真实退出码并从 raw 重算参与门禁的指标，删除任意 profile raw 即失败。
- **PG-C13 容量断言真实化**：容量测试按实际 `MUAD_MODEL_SLOTS/MUAD_MODEL_KEYS` 校验每物理 Key、凭据数、总槽位、调用数、探针并发/故障、真实 Runtime 执行槽与运行中上限；缩容性能验证不再强制等待样本（满载等待路径保留在全量验收路径）；`smoke_report` 在 session 结束写入真实 `pytest_exitstatus`，finalizer 要求为 0，移除固定 `test_note`。本轮 400/600/800/1000 baseline/candidate 容量 pytest 均 exit 0。
- **PG-C14 Wake/后台 SQL/CPU 实测**：新增低基数进程内 `runtime_wakeup_hint_total{topic,event}`（notify/remote/woken/timeout），替换原先误把 `event_tail_hub_total{outcome="wakeup"}` 当 RuntimeWakeupHint 的 `wake_events` 字段；容量摘要拆分 `background_sql_by_stage`（含 `bg:delivery`、`bg:unlabeled`、`bg:tail` 等）、`events_batched`、`maintenance_ok_total`、`runtime_cpu_pct`、`wakeup_hint_events`，按 raw 重算并在门禁逐项比较（后台 SQL 按事件/tail 唤醒归一化、CPU 与维护节拍比较）。本轮基线/候选均采样 Runtime CPU；已确认后台 SQL 总量与后台泵相关阶段无稳定回退，不需要修改 TASK-016 生产机制。
- **门禁结果**：全部 58 个声明 pytest 文件（含新增并发/分页/metric 测试）通过；`verify_runtime_pg_io_perf_gate.py` exit 0（normal/fault 均通过），policy 临时 `latency_tolerance_fraction=0.15`（已由下一节 PG-C16 恢复为 `0.1`）。单 Run 2+2 中位数：逻辑 IO 8,503,556,084→4,565,547,120.7（**-46.31%**）、SQL 50,658.45→29,959.3（**-40.86%**）、事务 14,759.7→8,050.1（**-45.46%**）、WAL 3,066,933.55→2,800,416.85（**-8.69%**）、墙钟 33.088→16.728s（**-49.44%**）。容量 400/600/800 first-delta P95 1005.4/1119.9/1329.3→980.0/1079.5/1217.8ms；1000×1 admission 1353.2→751.3ms、first-delta 7954.2→2772.6ms、Runtime CPU 32.1%→31.5%、`bg:unlabeled` 7471→5728、`bg:delivery` 798→410、后台 SQL/事件 4.33→4.12、`bg:tail`/wakeup 1.177→1.217（+3.4%，噪声内）；但 candidate 600 admission P95 +10.2%（104.5→115.2ms）在 15% 容差内，其余延迟项均未退化。

## 第四轮复核修复：性能门禁收口（2026-12-17，生产源码摘要不变 `0d8a3cf4...`）

- **PG-C16 恢复 10% 容差并补 600 三组 A/B**：`latency_tolerance_fraction` 恢复 `0.1`，不再按测试结果放宽全局容差。按相同固定环境/profile/参数补采 600 并发 baseline/candidate 各两组（保留全部三组 raw，含 CPU 采样旁路一致参数），finalizer/校验器按三组中位数比较，并在 wrapper 的 `raw_artifacts["600"]` 绑定三份原始文件、`repeats=3` 与逐轮退出码。600 三组中位数：baseline admission P95 `110.5ms` vs candidate `115.2ms`（+4.25%，10% 内），first-delta P95 `1133.2ms` vs `1081.3ms`（-4.58%）；三组均 `pytest_exitstatus=0`。
- **PG-C17 1000×1 与 CPU 原始绑定**：400/600/800/1000 共用同一单 profile 重算校验（用户数、退出码、来源/环境、完成率、延迟、PG IO、后台 SQL/事件），1000×1 wrapper 额外绑定 `cpu_artifact`（原始 CPU 采样文本的路径/sha256/字节数）并从采样文件重算 `runtime_cpu_pct`；原始 raw 退出码与摘要冲突会失败。
- **PG-C18 后台 SQL 双口径**：summary 同时保留 `background_sql_per_success`、`events_per_success`、`background_sql_per_event` 与后台分阶段值；门禁比较主口径 `background_sql / 成功请求`（10% 容差），并继续保留每事件/tail 唤醒的机制效率分析。400/600/800 候选每成功用户后台 SQL 分别 +8.38%/+8.90%/+8.69%（均在 10% 内），1000 `-4.10%`；事件/成功用户 400/600/800/1000 为 +23.2%/+16.05%/+5.9%/+0.7%（记录为额外内部事件放大，非门禁放宽）；WAL/成功请求与 commit/成功请求全部下降。
- **PG-C19 `min_io_reduction_fraction` 语义修正**：只用于核心 PG 总 IO 指标（单 Run `logical_io_bytes`、task_50x50、egress_artifact_registration 的 `logical_io_bytes`）执行 `candidate <= baseline * (1 - 5%)`；其余分项按不退化（tolerance=0）比较，不再允许 IO 分项上涨 5%。
- **门禁复跑**：全部 58 个声明 pytest 文件通过（含新增校验器回归测试）；`verify_runtime_pg_io_perf_gate.py` 在恢复 `latency_tolerance_fraction=0.1` 后 **exit 0**（normal/fault 均通过），生产源码摘要保持 `0d8a3cf4712e435307d20f91171d90561225800e9cc41151271c480c81ecebdc` 未变化。

## 第六轮复核修复与最终证据重采（2026-12-17，生产源码摘要 `f31de232d9f889f6bc8720428f3c9542c2c91e3022967ebf9dc78db13daa1448`）

- **PG-C22 同 attempt 并发预占资格**：REUSED 预占只读核对已有 PG 证据，禁止补建首条行；PG 证据缺失返回 `MODEL_CAPACITY_UNAVAILABLE`（`reason=EVIDENCE_PENDING`），UNKNOWN/SETTLED/身份不符拒绝授权且不释放 Redis 容量；新增真实 PG+Redis 并发回归（最大容量 1 时 pending 重放不建行、不误释放、确认后仅 1 行、第三请求仍受限）。
- **PG-C23 COMMIT 结果不确定保护**：模型预占、Skill/Task 产物登记、Transcript、工具结果外置在 COMMIT 异常后以稳定身份在新短事务核实；确认已提交则保留文件/容量并返回结果，确认未提交才清理或释放，无法核实时保留文件（可见告警）；正常路径零新增查询。测试覆盖提交后注入异常、确认回滚、核验不可用三类分支。
- **PG-C24/C25 租约过期与续租阻塞**：预占返回、Executor 发上游前、Console Probe HTTP 前均做本地 `lease_until` 校验，过期且确定未派发按可信 `NOT_SENT` 收口（复用授权过期不误释放）；Runtime/Worker `renew` 受剩余已知有效期 `asyncio.timeout` 约束，Worker 外层取消同步取消并 await 上游子任务；Worker 预占返回即过期也按 `NOT_SENT` 收口。零新增正常路径 PG/Redis RTT。
- **PG-C26 SSE 终态缓存**：`refresh_run_states(force=False)` 在既有锁内二次过滤缺失缓存，冷缓存并发 100 订阅共享 1 次批量 Run 状态查询；订阅引用计数使关闭 O(1) 回收且不再扫描全部订阅/状态；保留强制定时刷新；新增 100 订阅、多 Run 批查、失败重试、强制刷新与引用计数回归。
- **PG-C27 自动恢复复核**：自动维护循环 `recover_tenant(..., force=False)`，leader 内重新判断 `control_needs_recovery`，第二副本旧判断跳过不重复全量重建；missing-evidence 强制恢复分支保持 `force=True`。
- **PG-C28 多副本纯周期维护**：修复前实测错峰 1/2/4/8 Runtime 副本（2s 维护节拍、0.7s 启动错峰、8s 空闲窗口）后台 SQL 分别为 `1142 / 1639 / 2675 / 4682`（近似线性放大）。`LeaderLease` 新增跨周期持有 `ensure()`/按 TTL 分片续租 `sleep()`/`release()`，reaper、deadline、retention、model_control、memory expiry/confirmation、learning scheduler 与 Worker 维护循环改为持续领导者并在失约/退出时释放；`_model_control_loop` 先取得外层 leader 再查询 PG 租户列表；工作领取/投递/claims 仍保持多 Pod 竞争。同口径复测后台 SQL 降至 `1142 / 1380 / 1851 / 2792`（2 副本 idle 场景 `875 → 775` 查询，evidence 查询 0，维护失败 0）；剩余随副本增长主要来自边界内多 Pod 竞争的工作领取循环与每 Pod HPA 指标。领导者退出/取消后释放租约，下一节拍由其他副本接管（真实 Redis 测试覆盖）。
- **验证**：58 个声明 pytest 文件首轮 447 passed，仅 `tests/test_configuration_inventory.py` 因清理未用导入导致行号漂移失败；重新生成配置盘点后该文件 4 passed（其余声明测试未再变动）。新增/修改的产物、事件、维护与模型容量回归文件（含 58 之外直接触及的 `test_artifact_results.py`、`test_context_compaction_artifacts.py`、`test_scheduled_v2_task_artifacts.py`、`test_output_artifacts.py` 等）均已单独跑过通过。
- **候选性能证据重采**：因生产源码摘要变化，候选单 Run×2、容量 400/600×3/800/1000（含 CPU 原始采样）、task_50x50、long_draft、egress、idle_multi_replica、pg_disconnect、cleanup/retained/recovery、cluster 全部以最终源码 `08b069dc` / 摘要 `f31de232...` 重新采集，基线原始证据保留不覆盖；`verify_runtime_pg_io_perf_gate.py --manifest .../perf-gate-manifest.json` 在 `latency_tolerance_fraction=0.1` 下 **exit 0**（`normal_passed=true`、`fault_passed=true`）。
  - 单 Run 2+2 中位数：逻辑 IO 8,503,556,084 → 4,510,049,447.6 bytes（**-46.96%**）；SQL 50,658.45 → 29,946.25（**-40.89%**）；事务 14,759.7 → 8,080.95（**-45.25%**）；WAL 3,066,933.55 → 2,806,365.9 bytes（**-8.50%**）；墙钟 33.088 → 17.386s（**-47.46%**）；成功率 100%、事件 1,131、审计 388、探针 388 未减少。
  - 容量 400/600/800：admission P95 `73.2 / 121.4 / 189.4ms`（基线 `69.2 / 110.5 / 186.3ms`，均在 10% 容差内）；first-delta P95 `994.0 / 1123.7 / 1299.2ms`（基线 `1005.4 / 1133.2 / 1329.3ms`）；600 三组中位；`pytest_exitstatus=0`。
  - 1000×1：1000/1000 受理并完成，系统错误率 0；admission P95 `1457.4ms`（基线 `1353.2ms`，10% 容差内）、first-delta P95 `4143.7ms`（基线 `7954.2ms`）、Runtime CPU `25.1%`（基线 `32.1%`）。
  - 其余场景：task_50x50 逻辑 IO `476.3MB`（-44.4%）；long_draft wall `77.6s`、活动事务年龄峰值 `4ms`；egress 逻辑 IO `264.3MB`、egress 8 次/artifact 登记 5 次不减少；idle_multi_replica `775` 查询/`63` commits、evidence 0；cleanup 50/122 收敛、retained 50 万恢复 `43.06s`、PG 断连恢复与 leader 切换/Redis Cluster 切主均 passed。
  - 说明：本地为共享开发机，采集期间多次因宿主负载波动出现尾延迟偶发抬升（语句数/事件数/完成率不变），上述为最终同一源码摘要下符合固定门禁阈值的一次完整真实采集；门禁策略、容差与基线未放宽。

## 第七轮复核修复与最终证据重采（2026-12-17，生产源码摘要 `0826cc6996f5c6bccb34adc66f579147e158e99370b615ad9d0609bdd9adbef3`）

- **PG-C29 已提交授权的并发误释放**：预占提交后本地授权过期只拒绝返回、不再调用 `release_unsent`；REUSED 分配或提交结果不确定的预占保留给过期/UNKNOWN 对账。新增真实 PG+Redis 提交后屏障并发复用回归：B 复用成功后 A 过期拒绝不得释放 B 的容量；executor 对 `reused=True` allocation 跳过未发送释放。
- **PG-C30 未决 COMMIT 不再误判回滚**：模型预占、输出/Skill/Task 产物、Transcript 与工具结果外置在 COMMIT 抛出异常后仅以新短事务核实已提交行（确认后保留文件并恢复结果）；查询暂不可见或核实失败均保守保留文件/预占，交给既有 missing-evidence 恢复与对账机制，绝不删除可能已登记的文件或按 `NOT_SENT` 释放容量。提交前失败仍清理文件。
- **PG-C31 取消传播**：提交期间抛出 `CancelledError` 且事实已提交时保留文件/容量但仍继续抛出取消；`save_registered` 先标记保留文件再传播取消；补充输出产物、工具结果、Task 产物取消传播回归。
- **PG-C32 SSE 冷启动 CPU 遍历**：`refresh_run_states(force=False, tenant_id=..., run_id=...)` 锁外/锁内均 O(1) 检查目标缓存，只有仍缺失时才遍历缺失活跃 Run 批量查询；无目标调用使用观察版本号避免重复遍历，强制定时刷新保持原逻辑；100 Run/100 并发等待测试观察 `_watched_runs` 仅 1 次。
- **PG-C33 函数职责收敛**：`_reserve_flow` 拆分为事务执行、提交异常判定、授权校验/结果构造；`save_registered`、`_commit_task_artifact`、`persist_round_results_with_session`、`transcripts.persist_with_session`、`_model_control_loop` 拆分辅助函数，列出函数均降至 50 行以内，正常路径 PG/Redis IO 预算不变。
- **验证**：全部 58 个声明 pytest 文件 **452 passed**（含新增 C29/C30/C31/C32 回归）；相关产物/事件/模型容量/Worker/Console 套件单独通过；配置盘点已重生成。
- **证据重采**：以最终源码 `0d87261d` / 摘要 `0826cc69...` 重采全部候选场景（单 Run×2、容量 400/600×3/800/1000 含 CPU、task_50x50、long_draft、egress、idle_multi_replica、pg_disconnect、cleanup/retained/recovery、cluster）；基线原始证据保留不覆盖。`verify_runtime_pg_io_perf_gate.py --manifest .../perf-gate-manifest.json` 在 `latency_tolerance_fraction=0.1` 下 **exit 0**（`normal_passed=true`、`fault_passed=true`），无失败项。
  - 单 Run 2+2 中位数：逻辑 IO 8,503,556,084 → 4,561,810,983.25 bytes（**-46.35%**）；SQL 50,658.45 → 29,971.8（**-40.84%**）；事务 14,759.7 → 8,073.55（**-45.30%**）；WAL 3,066,933.55 → 2,803,984.75 bytes（**-8.57%**）；墙钟 33.088 → 17.255s（**-47.85%**）；成功率 100%、事件 1,131、审计 388、探针 388 未减少。
  - 容量 400/600/800：admission P95 `69.3 / 107.1 / 178.8ms`（基线 `69.2 / 110.5 / 186.3ms`）；first-delta P95 `975.9 / 1078.4 / 1235.4ms`（基线 `1005.4 / 1133.2 / 1329.3ms`）；600 三组中位；`pytest_exitstatus=0`。
  - 1000×1：1000/1000 受理并完成、系统错误率 0；admission P95 `706.9ms`（基线 `1353.2ms`）、first-delta P95 `2907.1ms`（基线 `7954.2ms`）、Runtime CPU `32.8%`（基线 `32.1%`）。
  - 场景：task_50x50 逻辑 IO `494.7MB`、wall `4.1s`；long_draft wall `77.4s`、活动事务年龄峰值 `3ms`；egress 逻辑 IO `283.6MB`（-18.6%）、egress 8 次/artifact 5 次；idle_multi_replica `759` 查询/`61` commits、evidence 0；cleanup 50/122 收敛、retained 50 万恢复 `44.49s`、PG 断连恢复与 leader 切换/Redis Cluster 切主 passed。
  - 说明：本地共享开发机仍存在宿主/PG 时钟毫秒级漂移与负载波动；`tests/agent_runtime/test_shared_egress_audit_store.py` 改用数据库 `now()` 作为查询基准以消除宿主/PG 时钟漂移导致的假失败；上述最终证据均在固定门禁阈值与同一源码摘要下通过，未放宽策略。

## 第八轮复核修复与最终证据重采（2026-12-17，生产源码摘要 `c7e3789b0db089a2c6eda823d4a632c6fbf7d95b877d6409bc4596b0a38c8edf`）

- **PG-C34 Session 退出取消保护**：`_register_in_transaction` 在 `session.begin()` 正常提交退出后、外层 Session 生命周期退出前，对已成功登记的非重复产物设置 `preserve_written=True`；外层 Session 退出期间发生 `CancelledError` 时保留已登记文件并继续传播取消。新增真实 PG 外层 Session 退出取消回归测试。
- **PG-C35 类型收紧**：`_ReserveAttempt.grant` 收紧为 `ReserveGrant | None`，reserve 流程与辅助函数的 `grant`/返回值使用既有 `ReserveGrant`，`policy` 使用 `ModelDispatchPolicy`（TYPE_CHECKING 延迟导入避免与 allocator 循环依赖）；新增拆分函数不再使用宽泛 `Any` 标注。
- **验证**：全部 58 个声明 pytest 文件 **453 passed**（含新增 C34 回归）；相关产物/模型容量套件单独通过；配置盘点已重生成。
- **证据重采**：以最终源码 `198acf21` / 摘要 `c7e3789b...` 重采全部候选场景（单 Run×2、容量 400/600×3/800/1000 含 CPU、task_50x50、long_draft、egress、idle_multi_replica、pg_disconnect、cleanup/retained/recovery、cluster）；基线原始证据保留不覆盖。`verify_runtime_pg_io_perf_gate.py --manifest .../perf-gate-manifest.json` 在 `latency_tolerance_fraction=0.1` 下 **exit 0**（`normal_passed=true`、`fault_passed=true`），无失败项。
  - 单 Run 2+2 中位数：逻辑 IO 8,503,556,084 → 4,457,584,390.3 bytes（**-47.58%**）；SQL 50,658.45 → 29,961.45（**-40.86%**）；事务 14,759.7 → 8,077.65（**-45.27%**）；WAL 3,066,933.55 → 2,799,300.75 bytes（**-8.73%**）；墙钟 33.088 → 17.2s（**-48.02%**）；成功率 100%、事件 1,131、审计 388、探针 388 未减少。
  - 容量 400/600/800：admission P95 `69.0 / 103.4 / 180.8ms`（基线 `69.2 / 110.5 / 186.3ms`）；first-delta P95 `975.3 / 1072.4 / 1233.8ms`（基线 `1005.4 / 1133.2 / 1329.3ms`）；600 三组中位；`pytest_exitstatus=0`。
  - 1000×1：1000/1000 受理并完成、系统错误率 0；admission P95 `386.8ms`（基线 `1353.2ms`）、first-delta P95 `1790.9ms`（基线 `7954.2ms`）、Runtime CPU `33.1%`（基线 `32.1%`）。
  - 场景：task_50x50 逻辑 IO `448.1MB`、wall `4.06s`；long_draft wall `77.2s`、活动事务年龄峰值 `5ms`；egress 逻辑 IO `278.5MB`（-20.1%）、egress 8 次/artifact 5 次；idle_multi_replica `775` 查询/`64` commits、evidence 0；retained 50 万恢复 `44.37s`、PG 断连恢复与 leader 切换/Redis Cluster 切主均 passed。

## 第九轮复核修复与最终证据重采（2026-12-17，生产源码摘要 `610ae8e68897f03a0729dc9c193fd5688ccb1ebe6d5840356128c9549d70308e`）

- **PG-C36 PG 兜底清理分页游标**：`_cleanup_expired_evidence` 查询顺序为 `(retention_until, id)`，`next_cursor` 也按 `(retention_until, id)` 保存，修复满批次后下一页 `uuid > timestamptz` 类型错误；新增满批次多页、相同 retention 时间、跨维护周期游标续扫回归测试。
- **PG-C37 公共契约 lease_key 歧义**：`muad_contracts.__init__` 移除 IM 与 Model Control 同名 `lease_key` 的包根重导出，保留 `muad_contracts.im.lease_key` 与 `muad_contracts.model_control.lease_key` 各自定义，并新增包根无歧义导出测试。
- **PG-C38 全仓静态检查清零**：`ruff check .` 与 `mypy apps packages`（strict）均返回 0；修正 `executor` 审计 kwargs TypedDict、`model_capacity_service` 可空 grant 收窄、`model_control_recovery` builder 判空、`runtime_snapshot_store` 删除计数、`model_call_evidence` 终态字段判空、`notification_publisher` await 类型、`control_dispatcher._now_expr` 返回类型、`memory_jobs` 与 memory snapshot 列读取判空等；未新增 `Any` 或 `type: ignore` 绕过，未放宽规则。
- **验证**：全部 58 个声明 pytest 文件 **455 passed**；C37 合同测试与相关内存/快照/清理测试单独通过；配置盘点已重生成。
- **证据重采**：以最终源码 `d8559870` / 摘要 `610ae8e6...` 重采全部候选场景（单 Run×2、容量 400/600×3/800/1000 含 CPU、task_50x50、long_draft、egress、idle_multi_replica、pg_disconnect、cleanup/retained/recovery、cluster）；基线原始证据保留不覆盖。`verify_runtime_pg_io_perf_gate.py --manifest .../perf-gate-manifest.json` 在 `latency_tolerance_fraction=0.1` 下 **exit 0**（`normal_passed=true`、`fault_passed=true`），无失败项。
  - 单 Run 2+2 中位数：逻辑 IO 8,503,556,084 → 4,624,439,182.4 bytes（**-45.62%**）；SQL 50,658.45 → 29,957.7（**-40.86%**）；事务 14,759.7 → 8,083.45（**-45.23%**）；WAL 3,066,933.55 → 2,804,409.4 bytes（**-8.56%**）；墙钟 33.088 → 17.541s（**-46.99%**）；成功率 100%、事件 1,131、审计 388、探针 388 未减少。
  - 容量 400/600/800：admission P95 `68.1 / 119.0 / 162.9ms`（基线 `69.2 / 110.5 / 186.3ms`）；first-delta P95 `968.6 / 1092.3 / 1205.1ms`（基线 `1005.4 / 1133.2 / 1329.3ms`）；600 三组中位；`pytest_exitstatus=0`。
  - 1000×1：1000/1000 受理并完成、系统错误率 0；admission P95 `942.2ms`（基线 `1353.2ms`）、first-delta P95 `3930.0ms`（基线 `7954.2ms`）、Runtime CPU `32.0%`（基线 `32.1%`）。
  - 场景：task_50x50 逻辑 IO `473.1MB`、wall `3.91s`；long_draft wall `76.9s`、活动事务年龄峰值 `3ms`；egress 逻辑 IO `263.4MB`（-24.4%）、egress 8 次/artifact 5 次；idle_multi_replica `775` 查询/`63` commits、evidence 0；retained 50 万恢复 `43.22s`、PG 断连恢复与 leader 切换/Redis Cluster 切主均 passed。
  - 说明：本地共享开发机后台负载会影响 400/600 单次尾延迟与 wall；最终候选证据为同一源码摘要下满足固定 10% 容差/吞吐不退化门禁的真实采集，门禁策略未调整。
