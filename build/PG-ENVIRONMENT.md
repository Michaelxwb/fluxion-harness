# 生产 PostgreSQL 环境实测记录（2026-12-16）

来源：在 `muad-agent-runtime-6fc8f9d54d-9jm2q` Pod 内执行只读探针
`scripts/probe_runtime_pg.py`（`default_transaction_read_only=on`、`statement_timeout=5s`，
通过 `DATABASE_URL` 连接，不打印连接串/密码）。

重跑方式：

```bash
kubectl -n muad exec -i muad-agent-runtime-6fc8f9d54d-9jm2q -- \
  python3 - < scripts/probe_runtime_pg.py
```

## 实例与配置

| 项目 | 实测值 |
|---|---|
| 版本 | PostgreSQL `15.5`（`server_version_num=150005`），非 replication 节点，只读探针确认 `read_only=on` |
| 数据库 | `muad_db` |
| 复制 | 主库；`pg_stat_replication` 有一个 `streaming`/`quorum` standby，`replay_lag≈0.4ms` |
| 扩展 | 仅 `plpgsql`；**没有 `pg_stat_statements`**，`shared_preload_libraries` 为空 |
| 统计视图 | `pg_stat_wal` 可用；**PG 15 没有 `pg_stat_io`**；`track_io_timing=off`；`log_min_duration_statement=500ms` |
| 连接上限 | `max_connections=2000`；探针时 159 个 idle 连接、1 个 idle in transaction（约 2.7s）、无锁等待 |
| WAL / 复制 | `wal_level=replica`、`synchronous_commit=on`、`max_wal_size=1024MB`、`min_wal_size=80MB`、`archive_mode=on`（`archive_command=/bin/true`） |
| 内存/并行 | `shared_buffers≈409MB`、`work_mem=4MB`、`maintenance_work_mem=64MB`、`effective_cache_size=4GB`、`max_parallel_workers=8` |
| 其他 | `jit=on`、`autovacuum=on`（`vacuum_scale_factor=0.05`、`analyze_scale_factor=0.02`）、`idle_in_transaction_session_timeout=0`、`lock_timeout=0`、`random_page_cost=4`、`effective_io_concurrency=1` |
| 迁移版本 | `alembic_version=0067`（仓库当前 head 为 `0069`，生产落后 0068/0069 两版） |

## 实时活动与 PG 负载证据

探针快照：

- `pg_stat_activity`：159 个 idle、1 个 `idle in transaction`（2.7s）、无锁等待；
- 数据库累计：`xact_commit=356,870`、`xact_rollback=1,589,848`（rollback 是 commit 的约 4.45 倍）；
- 5 秒采样速率（当前库）：
  - `xact_commit/s=32.4`，**`xact_rollback/s=155.2`**
  - `blks_read/s=0.2`，**`blks_hit/s=14,773.2`**
  - **`tup_returned/s=178,648.4`**，`tup_fetched/s=164.2`
  - `tup_inserted/s=1.0`，`tup_updated/s=2.6`，`tup_deleted/s=0`
- 结论：生产空闲/低流量下存在大量**只读回滚事务**（与 `pool_pre_ping` 隐式事务、1s 轮询查询吻合）和巨大的 `tup_returned`/`blks_hit`（缺失索引导致的大表/循环 seq scan）。
- 2026-12-16 复跑（加入 `RuntimeSnapshot` 重复率查询后）观测到 PG 统计计数被重置过：
  `xact_commit=7,599`、`xact_rollback=34,050`、`pg_stat_wal.records=12,640`，空闲采样仍为
  `xact_commit/s=29.4`、`xact_rollback/s=139.6`。各表 `n_live_tup`/`n_tup_*` 在统计重置后可能严重失真
  （例如 `runtime_snapshot` 的 `n_live_tup=1`，真实非软删行是 1,649），**行数和大小类结论以直接 count 为准**。
- 上述统计重置的原因目前**无法确认**：生产 PG 无法登录后台查看日志；`pg_stat_database.stats_reset` 两次均为 NULL，更像实例重启/崩溃恢复或平台侧操作，尚不能定性。已给 `scripts/probe_runtime_pg.py` 增加 `pg_postmaster_start_time()`/`uptime`/`pg_conf_load_time()`/`backend_start` 输出，下一次只读探测可通过 SQL 判断是否发生实例重启；应用代码本身没有重启/管理 PG 的语句，当前低负载与无 deadlock/rejected 也不支持代码直接导致重启的结论。

## 表规模与 Seq Scan（pg_stat_user_tables）

> 注意：部分 `n_tup_*` 是统计重置后的累计值，和 `n_live_tup` 不能直接对比；重点看 `size` 和 `seq_scan/seq_rows` 的相对量级。

| 表 | 大小 / 估算行数 | 关键观测 |
|---|---|---|
| `runtime.canonical_event` | 321 MB（heap 126 + idx 54 + TOAST 约 141） / live≈210k | **`seq_scan=2,979`、`seq_rows=585,423,309`**；`hot_upd=0`；现有索引没有 retention/摘要/恢复选项等 partial index |
| `runtime.runtime_snapshot` | **39.7 MB / 实际 1,649 行（约 24 KB/行，TOAST 37.1 MB）** | `n_live_tup` 因统计重置显示 1，不可用；**content_hash 重复率 93.2%**（1,649 行仅 112 个不同 hash，冗余 1,537 行，重复体积约 35.3 MB） |
| `runtime.egress_audit` | 61 MB / live≈402 | 索引合计约 34 MB（表/索引膨胀明显，需结合 pgstattuple 复核；本次只能看统计） |
| `runtime.tool_call_audit` | 40 MB / live≈32k | 写入/索引膨胀明显；查询扫描极少 |
| `runtime.model_invocation_audit` | 19 MB / live≈32k | — |
| `runtime.model_call_lease` | 13 MB / live≈32k | **`seq_scan=1,441`、`seq_rows=45,445,473`**；大量 SETTLED 历史行堆积，缺少匹配查询的索引 |
| `runtime.model_capacity` | 128 KB / live≈4 | `seq_scan=2,972`、`seq_rows=11,888`（小表但高频扫描） |
| `runtime.model_dispatch_state` | 128 KB / live≈3 | `seq_scan=2,114`、`seq_rows=4,637` |
| `runtime.memory_consolidation_job` | 13 MB / live≈1,374 | `seq_scan=2,984`、`seq_rows=4,074,416`；现有 tenant 前缀索引不匹配全局 claim 查询 |
| `runtime.user_memory` | 208 KB / live≈0（统计重置后） | `seq_scan=78,637`、`seq_rows=943,644`；过期全局扫描无匹配索引 |
| `runtime.tool_result_inbox` | 120 KB / live≈0 | `seq_scan=83,686`、`seq_rows=1,506,348`（late 分支无匹配索引） |
| `runtime.tool_control_outbox` | 72 KB / live≈0 | `seq_scan=82,378`（1s 控制循环空扫） |
| `runtime.channel_notification` | 2.3 MB / live≈33 | `seq_scan=2,760`、`seq_rows=5,155,183`（保留/通知查询缺匹配索引） |
| `runtime.run_continuation` | 2.3 MB / live≈1,626 | `seq_scan=7,963`、`seq_rows=12,875,094`（claim 查询无匹配索引/谓词） |
| `runtime.run_record` | 2.5 MB / live≈1,648 | `seq_scan=1,457`、`seq_rows=2,388,674`；`ix_run_record_running_lease_until` scan≈5,884 |
| `runtime.conversation` | 1.7 MB / live≈155 | `seq_scan=0`；`ix_conversation_tenant_user_agent_update_time` scan≈105；`hot_upd≈45` |
| `task.task_execution` | 8.7 MB / live≈0（统计可能过期） | `seq_scan=8,315`、`seq_rows=5,296,655`；`ix_task_execution_running_lease_until` scan=0；`ix_task_execution_status_not_before_priority_create_time` scan≈47,700 |
| `task.task_event` | 3.9 MB / live≈0 | — |
| `task.task_schedule` | 144 KB / live≈0 | `seq_scan=12,454`、`seq_rows=174,356` |
| `task.runtime_result_outbox` | 176 KB / live≈0 | `seq_scan=61,778`、`seq_rows=1,112,004` |
| `task.workspace_lease` | 5.5 MB / live≈19,718 | 软删除租约积累，相关索引扫描约 10k |

索引方面：`invalid indexes: none`；现有生产索引与新设计计划中的索引多数尚未存在：
- 没有 `ix_canonical_event_retention` / summary / memory_resume / artifacts 等 partial index；
- 没有全局 memory job/expiry/confirmation partial index；
- 没有 `tool_result_inbox` late partial index；
- 没有 `run_record` claim、`run_continuation` claim、`channel_notification` retention/snapshot 匹配索引；
- `ix_runtime_snapshot_content_hash` 扫描次数为 0；但生产 `RuntimeSnapshot` 重复率很高（见上）。

## pg_stat_statements / IO 受限项

- `pg_stat_statements` 未安装且 `shared_preload_libraries` 为空；`pg_stat_io` 在 PG 15 不存在；
  `track_io_timing=off`。
- 因此本需求验收不能依赖生产 `pg_stat_statements` / `pg_stat_io`（除非运维另行配置 preload，
  本次前提无法改配置）；应改用：
  - 生产：`pg_stat_database`、`pg_stat_user_tables`、`pg_stat_user_indexes`、`pg_stat_wal`、
    `pg_stat_activity`、`pg_stat_replication`、`log_min_duration_statement` 慢日志；
  - 本地/staging：同 profile 的 `EXPLAIN (ANALYZE, BUFFERS)` 与本地 `pg_stat_statements`。

## 对设计与需求的直接影响

1. **P0 优先级被生产证据坐实**：
   - idle 状态仍有 `xact_rollback≈155/s`、`tup_returned≈179k/s`、`blks_hit≈14.8k/s`；
     `pool_pre_ping` 隐式事务 + 1s 循环空扫 + 缺失索引是当前真实负载，不是仅本地基线现象。
2. **必须新增/收敛的索引（按实测 seq scan 优先级）**：
   - `canonical_event` retention（stream + visible history）与相关 partial index；
   - `run_continuation` / `run_record` / `task_execution` / `task_schedule` 的 claim 查询匹配索引或查询谓词修正；
   - `channel_notification` retention/快照查询索引；
   - `memory_consolidation_job` 全局 claim、`user_memory` 全局 expiry、`run_interrupt` 全局确认过期；
   - `tool_result_inbox` late 分支、`channel_upload` 过期清理；
   - `model_*` 三张 live 表随 Redis 迁移删除，不再为新索引投入。
3. **`RuntimeSnapshot`：读放大 + 共享去重都成为明确优化项**：
   - 实际表 39.7 MB / 1,649 行，平均约 24 KB/行（TOAST 37.1 MB），`runtime_snapshot_pkey` 在短窗内
     仍扫描约 3.9k 次；`execution_checkpoint` 等路径必须改成只 select 必要列，不能整行加载；
   - 1,649 行里只有 112 个不同 `content_hash`：**重复行 1,537（93.2%），重复体积约 35.3 MB**；
     顶级 hash 分别有 130/94/83/82/79 copies。生产数据推翻了此前基于本地 4KB 样本的
     “共享去重低收益”判断：`RuntimeSnapshot` 按 `(tenant_id, content_hash)` 共享应重新纳入本设计，
     但需保留严格内容一致性预检、引用保护的保留清理，以及 `snapshot.run_id` 依赖改造的完整校验。
4. **模型控制迁移到 Redis 的依据更强**：`model_call_lease` 已有 3.2 万行、45M 行 seq scan，
   `model_capacity`/`model_dispatch_state` 小表也被高频扫描；删除 live 表并迁 Redis 可直接消除。
5. **生产迁移版本是 `0067`，仓库 head 是 `0069`**：实施新迁移前需确认部署链先补齐
   0068/0069，或在发布计划中显式包含它们；不能假设生产已经在 0069。
6. **`idle_in_transaction_session_timeout=0`**：数据库不会自动终止长事务；draft guard
   改 Redis 租约的设计必要，且需在验收中确认长命令期间无 PG 长事务。
7. **PG HA 现状**：主库 + streaming/quorum standby，复制延迟很小；PG 侧不需要像 Redis 那样做
   无副本/无持久化的降级，但仍需保持 `synchronous_commit=on` 的事实不被应用改动。


## CI / 本地版本对齐

- 生产 PostgreSQL 为 15.5；CI workflows 的 Postgres service 已从 `postgres:16` 改为 `postgres:15.5`（保持与生产同 major/minor/patch，避免 planner/统计视图差异掩盖问题）。
- 本地共享 `local_postgres` 暂保持 `postgres:15`（当前 15.18）；如需精确复现生产计划，使用独立 `postgres:15.5` 容器/数据目录，不直接降级共享数据目录。
