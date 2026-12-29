# 两次提交的联合返修与复核

本轮以 `690bc2d2d` 为起点，对照 `b69a5b2a5` 和审查中的故障时序。保留 A、B、C、D 的压测文件及原判定。返修没有新增数据库表、迁移或对外 BFF 端点，未更改 MSSWWEB 的请求、响应或 SSE 格式。

## 故障与保护条件

| 审查项 | 修改及复核重点 |
|---|---|
| P1-01 | Gateway 在 HTTP 开始发送请求头时记下发送状态。取消发生在授权或连接池等待中时释放原占位。已可能发送且尚未受理时只核实原提交，已受理后按原 Run 续读。真实本地 HTTP 连接与 Redis 分别覆盖三个时点。 |
| P1-02 | 同一租约下，在重领脚本中核实未返回的 ID 是否仍在 PEL。只有确认消失才释放本地项。跨页回扫排除发出请求时正在本地处理的 ID，避免等待期间已确认的记录再次入队。用真实 XACK 后丢响应、未提交、尚年轻与到期重领作对照。 |
| P1-03 | Connector 按分片和停止流隔离。活跃帧和等待帧共用原上限，容量大于一时单片不能占最后一席。满片共用退避，入口满时记失败并告警。直发失败交由批次日志保留原事件，重试前重验租约。接管的未发布批次仍挡住同来源后续普通消息。停止流等待在途登记和首次尝试，普通流重试期间可继续发布停止。 |
| P1-04 | 下一次主模型首次开始事件携带被舍弃或已消费回复的调用身份，复用已有提交。恢复仍要求成功结算并核对模型与调用链。覆盖空答、验证器拒绝、连续挂起与真正未知结算。 |
| P2-01 | 预取时实施来源额度，超额载荷留在 PEL，按游标补取。以接管水位区分本租约新读与旧消息。新停止有独立的读取和执行额度，旧停止只核实既有裁决。覆盖同分片跨页、多忙片轮转、同名读者重新接管和停止并发。 |
| P2-02 | Worker 仅清除失败的纯摘要提交，主事件、混合提交和失租仍关闭写入。Runtime 只在摘要需要核验时使用保存点，SQL 失败后保留外层历史读取。覆盖 PostgreSQL 锁超时。 |
| P2-03、04 | 使用准备阶段的原始参数计算异步身份。恢复时先核对冻结的 Skill、工具、参数及操作水位，再折叠未确认写入。只解除有相应可信结果的调用，保留歧义和其他未决写入。 |
| P2-05 | 暂存目录跨轮限量扫描，核验宽限期、登记、引用、文件身份、硬链接与写入锁。覆盖空目录、半写、重命名、清理中断与活跃写入。 |
| P2-06 | 事件与登记使用游标分页。每轮限量检查一页事件并集中读取写入证据。各清理阶段独立提交，扫描文件期间不持有前面阶段的事件锁。被保护的 Run 仍需核对其关联写入事实。 |
| P2-07 | 当前可见线程确有相应助手正文或附件才能自动标读。终态按 Run 判断，提问等回执按事件核对，旧历史无法代读新 Run。 |
| P2-08 | 按 interaction_id 维护请求、错误和幂等键。不同问题的成功回执分别生效，同轮成功合并刷新列表和徽标，换页及失效后的回执不再更新。 |
| 验收 01 | 通用报告与专项对照复用成功判定，核实唯一 Run、SSE、数据库终态和唯一完成事件。缺失、重复和失败均剔出成功样本，HTTP 500 不计正常过载。 |
| 验收 02 | 实时通知先连接，收到 ready 后按水位校准。连接、快照、REST 轮询、同一用户和 Run 从提交到收到通知的耗时分列。后者包含业务处理时间。没有通知帧时报告缺失。 |
| 验收 03 | Kustomize 与 Helm 为 Console 各 Pod 提供独立可写的多进程指标目录，保留实际进程覆盖检查。复核部署模板和本机多进程聚合。 |

## 验收范围

复跑入口为 `code-flow task finish .code-flow/tasks/2026-12-26/agent-loop-performance/agent-loop-performance.md --task TASK-048 --json`。本轮使用独立 PostgreSQL 和 Redis。测试结果以任务文档的 Verification 为准。历史性能未通过项继续保留，需以修复构建重新做等负载交替对照。本轮未执行多节点共享卷文件锁验证、仓外 BFF 联调、真实浏览器和企微验收。未能在历史中核实对应事件的任务回执仍保留未读。


## 事件清理的数据库开销

使用本机隔离 PostgreSQL 15.18，读取 `690bc2d2d` 和当前工作区的清理函数。同库同数据，按租户分别测试，每次用保存点回滚，保留所有轮次。计数取 SQLAlchemy 在该函数内实际执行的 SQL，排除保存点和后续计划采样。逻辑块取第一条加锁候选查询的 `EXPLAIN (ANALYZE, BUFFERS)` 根计划节点，合计共享命中和读取。该值只覆盖候选查询。

| 样本 | 单轮删除量 | 单轮 SQL，原版 → 返修 | 候选逻辑块，原版 → 返修 |
|---|---:|---:|---:|
| 20,000 条普通流事件 | 均为 200 | 3 → 3 | 652、660 → 222、222 |
| 199 条普通事件和 1,000 个独立 Run 的未决写 | 均为 199 | 2,004 → 4、4 | 672 → 222、222 |

两租户样本均使用 `generate_series` 生成独立事件和 Run，事件时间从数据库当前时间前 30 小时开始，依序间隔 1 毫秒。普通事件用 `MESSAGE_DELTA`，未决写使用 `TOOL_CALL_STARTED`，写入状态为 `STARTED`，效果为 `WRITE`。数据入库后执行 `ANALYZE runtime.canonical_event`，用 `RetentionPolicy(1, 30, 0, 30)` 和默认批量调用 `cleanup_stream_replay`。保存点外不修改原数据。单个大 Run 的写入证据仍需完整核验。样本仅用于检查回收成本，不推断整版吞吐和尾延迟。

<details>
<summary>本机采样原始输出</summary>

```text
typical old deleted 200 queries 3 elapsed_ms 34.566 candidate_ms 6.565 candidate_blocks 652
  ix_run_record_tenant_create_time 1 2
  uq_memory_job_run 1 2
typical new deleted 200 queries 3 elapsed_ms 7.707 candidate_ms 0.241 candidate_blocks 222
  ix_canonical_event_stream_retention 1 9
  ix_canonical_event_stream_retention 1 15
  ix_run_record_tenant_create_time 1 2
  uq_memory_job_run 1 2
typical old deleted 200 queries 3 elapsed_ms 9.841 candidate_ms 5.539 candidate_blocks 660
  ix_run_record_tenant_create_time 1 2
  uq_memory_job_run 1 2
typical new deleted 200 queries 3 elapsed_ms 5.72 candidate_ms 0.238 candidate_blocks 222
  ix_canonical_event_stream_retention 1 9
  ix_canonical_event_stream_retention 1 15
  ix_run_record_tenant_create_time 1 2
  uq_memory_job_run 1 2
protected new deleted 199 queries 4 elapsed_ms 15.153 candidate_ms 0.239 candidate_blocks 222
  ix_canonical_event_stream_retention 1 9
  ix_canonical_event_stream_retention 1 15
  ix_run_record_tenant_create_time 1 2
  uq_memory_job_run 1 2
protected old deleted 199 queries 2004 elapsed_ms 4837.326 candidate_ms 1.926 candidate_blocks 672
protected new deleted 199 queries 4 elapsed_ms 8.606 candidate_ms 0.241 candidate_blocks 222
  ix_canonical_event_stream_retention 1 9
  ix_canonical_event_stream_retention 1 15
  ix_run_record_tenant_create_time 1 2
  uq_memory_job_run 1 2
```

</details>

## 固定放行性能回退

[固定放行复核和实验附件](../codebase-simplification/codebase-simplification.048-attribution.md)保留两版各 96 条成功记录及所有慢样本。正序 D 比 C 快 3.82 秒，反序慢 22.67 秒。反序 D 末 8 条全部由同一副本完成。两对的 Worker 每成功 CPU 都上升。历史业务窗缺少逐 SQL 增量和子进程 CPU，尚不能将回退归因到某条 SQL 或工作区获取实现。保留原有性能未通过结论。

## 联合验收记录

2026 年 12 月 27 日，基于 `690bc2d2da8e` 的本地返修。使用隔离 PostgreSQL 15.18 和 Redis 6.2.20，独立迁移模板和克隆库。TASK-048 最后一轮 6 条声明命令全部通过，共 1101 项 pytest，无失败或跳过。下表按命令汇总。

| 声明组 | 通过 | 失败 | 跳过 | 耗时（秒） |
|---|---:|---:|---:|---:|
| loop-048-msswweb | 43 | 0 | 0 | 16.2 |
| loop-048 | 188 | 0 | 0 | 123.5 |
| review-im | 292 | 0 | 0 | 50.2 |
| review-recovery | 376 | 0 | 0 | 75.7 |
| review-console | 202 | 0 | 0 | 49.3 |
| review-typecheck | TypeScript 通过 | 0 | — | 3.2 |

声明测试有变更，执行时工作区含未提交改动。Ruff 覆盖修改的 Python 文件，`mypy apps packages` 覆盖 821 个源文件，前端 TypeScript 检查通过。另经 `kubectl kustomize` 渲染默认 1×4、Helm 渲染 1×4 和 2×2，均确认 Console 的进程指标目录与 Pod 内可写挂载一致。未将模板应用到集群。

- 首轮前两组通过。消息链路 283 项中 2 项失败，触发条件为三个繁忙分片轮转时只剩一个名额，以及同一满片的多个用户挤占最后一个名额。修正轮转与分片额度后重验。进一步覆盖登记中停止、旧批待重试、回扫并发确认、同名读者跨租约和停机释放。
- 第二轮 MSSWWEB 43 项通过。原联合组 188 项中，空载计量用例 `test_pg_two_idle_windows_exclude_sampler_queries_and_reject_business_reads` 观测到 131 个缓存命中块和 2 次提交。事后检查未发现残留业务会话，单独复跑通过，整轮重跑保留原阈值。两次中断后未执行的命令不计为通过。
- 独立 PostgreSQL 实例中，迁移模板的克隆库在无业务连接时，自动清理进程 6 次巡检都观察到 131 个命中块、2 次提交、2,087 行返回、14 行获取，关停自动清理的前后两段均无增量。空库同时对照只有 73 个命中块。计数与原失败吻合，但原失败窗缺少对应进程日志，未作确定归因或扣减。加速巡检只用于独立诊断容器。联合验收库未修改自动清理参数。

<details>
<summary>自动清理独立对照的配置、服务器日志和增量</summary>

```text
2026-12-27 UTC — PostgreSQL autovacuum idle fingerprint, independent reproduction only
postgres:15 / 15.18 (Debian 15.18-1.pgdg13+1) / sha256:74e110c41804365e3915fcc09d5e7a1eff50161aaa94d5da0e58e0cd75ae509c
Ephemeral dedicated Docker instance. No shared test database or Redis connection.
autovacuum_naptime=2s (accelerated), log_min_messages=debug2, log_autovacuum_min_duration=0, shared_preload_libraries=pg_stat_statements
muad_template migrated with tests.acceptance.datastores._migrate_to_head at repository migration head.
CREATE DATABASE muad_trial TEMPLATE muad_template. CREATE DATABASE empty_trial with default template1.
Connected to each target once with SELECT 1, closed and waited 1.15s. All samples below via postgres database only.
Sample clock_timestamp(), datname and the cumulative fields below FROM pg_stat_database, autocommit, ~48ms sleep between samples.
Phase 1 off at 10:55:30.114 UTC (4.1s) zero non-zero deltas. Phase 2 on (11s requested, 160ms settle), then phase 3 off (4.1s) zero non-zero deltas.
All six worker starts for each target match six distinct increments. No client sessions added and no row mutations in those windows.
The empty database control has a different block and tuple signature. Do not subtract any constant from measured results.
The independent reproduction identifies a precise possible source; no original backend log is claimed for previous failures.

Redacted server logs
2026-12-27 10:55:28.943 UTC [103] client backend muad_trial LOG:  connection authorized: user=postgres database=muad_trial
2026-12-27 10:55:28.945 UTC [103] client backend muad_trial LOG:  disconnection: session time: 0:00:00.010 user=postgres database=muad_trial
2026-12-27 10:55:28.957 UTC [104] client backend empty_trial LOG:  connection authorized: user=postgres database=empty_trial
2026-12-27 10:55:28.960 UTC [104] client backend empty_trial LOG:  disconnection: session time: 0:00:00.011 user=postgres database=empty_trial
2026-12-27 10:55:34.236 UTC [1] postmaster  LOG:  parameter "autovacuum" changed to "on"
2026-12-27 10:55:34.644 UTC [106] autovacuum worker  DEBUG:  autovacuum: processing database "empty_trial"
2026-12-27 10:55:35.042 UTC [107] autovacuum worker  DEBUG:  autovacuum: processing database "muad_trial"
2026-12-27 10:55:36.644 UTC [111] autovacuum worker  DEBUG:  autovacuum: processing database "empty_trial"
2026-12-27 10:55:37.045 UTC [112] autovacuum worker  DEBUG:  autovacuum: processing database "muad_trial"
2026-12-27 10:55:38.651 UTC [116] autovacuum worker  DEBUG:  autovacuum: processing database "empty_trial"
2026-12-27 10:55:39.046 UTC [117] autovacuum worker  DEBUG:  autovacuum: processing database "muad_trial"
2026-12-27 10:55:40.754 UTC [121] autovacuum worker  DEBUG:  autovacuum: processing database "empty_trial"
2026-12-27 10:55:41.045 UTC [122] autovacuum worker  DEBUG:  autovacuum: processing database "muad_trial"
2026-12-27 10:55:42.755 UTC [126] autovacuum worker  DEBUG:  autovacuum: processing database "empty_trial"
2026-12-27 10:55:43.047 UTC [127] autovacuum worker  DEBUG:  autovacuum: processing database "muad_trial"
2026-12-27 10:55:44.758 UTC [131] autovacuum worker  DEBUG:  autovacuum: processing database "empty_trial"
2026-12-27 10:55:45.050 UTC [132] autovacuum worker  DEBUG:  autovacuum: processing database "muad_trial"
2026-12-27 10:55:45.432 UTC [1] postmaster  LOG:  parameter "autovacuum" changed to "off"

Per-worker deltas
muad_trial worker_pid=107, counter_observed=2026-12-27T10:55:35.051+00:00, elapsed_ms=9, delta={"xact_commit": 2, "xact_rollback": 0, "blks_hit": 131, "blks_read": 0, "tup_returned": 2087, "tup_fetched": 14, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0, "sessions": 0}
muad_trial worker_pid=112, counter_observed=2026-12-27T10:55:37.056+00:00, elapsed_ms=11, delta={"xact_commit": 2, "xact_rollback": 0, "blks_hit": 131, "blks_read": 0, "tup_returned": 2087, "tup_fetched": 14, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0, "sessions": 0}
muad_trial worker_pid=117, counter_observed=2026-12-27T10:55:39.061+00:00, elapsed_ms=15, delta={"xact_commit": 2, "xact_rollback": 0, "blks_hit": 131, "blks_read": 0, "tup_returned": 2087, "tup_fetched": 14, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0, "sessions": 0}
muad_trial worker_pid=122, counter_observed=2026-12-27T10:55:41.064+00:00, elapsed_ms=19, delta={"xact_commit": 2, "xact_rollback": 0, "blks_hit": 131, "blks_read": 0, "tup_returned": 2087, "tup_fetched": 14, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0, "sessions": 0}
muad_trial worker_pid=127, counter_observed=2026-12-27T10:55:43.065+00:00, elapsed_ms=18, delta={"xact_commit": 2, "xact_rollback": 0, "blks_hit": 131, "blks_read": 0, "tup_returned": 2087, "tup_fetched": 14, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0, "sessions": 0}
muad_trial worker_pid=132, counter_observed=2026-12-27T10:55:45.075+00:00, elapsed_ms=25, delta={"xact_commit": 2, "xact_rollback": 0, "blks_hit": 131, "blks_read": 0, "tup_returned": 2087, "tup_fetched": 14, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0, "sessions": 0}
empty_trial worker_pid=106, counter_observed=2026-12-27T10:55:34.651+00:00, elapsed_ms=7, delta={"xact_commit": 2, "xact_rollback": 0, "blks_hit": 73, "blks_read": 0, "tup_returned": 875, "tup_fetched": 14, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0, "sessions": 0}
empty_trial worker_pid=111, counter_observed=2026-12-27T10:55:36.656+00:00, elapsed_ms=12, delta={"xact_commit": 2, "xact_rollback": 0, "blks_hit": 73, "blks_read": 0, "tup_returned": 875, "tup_fetched": 14, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0, "sessions": 0}
empty_trial worker_pid=116, counter_observed=2026-12-27T10:55:38.660+00:00, elapsed_ms=9, delta={"xact_commit": 2, "xact_rollback": 0, "blks_hit": 73, "blks_read": 0, "tup_returned": 875, "tup_fetched": 14, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0, "sessions": 0}
empty_trial worker_pid=121, counter_observed=2026-12-27T10:55:40.765+00:00, elapsed_ms=11, delta={"xact_commit": 2, "xact_rollback": 0, "blks_hit": 73, "blks_read": 0, "tup_returned": 875, "tup_fetched": 14, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0, "sessions": 0}
empty_trial worker_pid=126, counter_observed=2026-12-27T10:55:42.766+00:00, elapsed_ms=11, delta={"xact_commit": 2, "xact_rollback": 0, "blks_hit": 73, "blks_read": 0, "tup_returned": 875, "tup_fetched": 14, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0, "sessions": 0}
empty_trial worker_pid=131, counter_observed=2026-12-27T10:55:44.771+00:00, elapsed_ms=13, delta={"xact_commit": 2, "xact_rollback": 0, "blks_hit": 73, "blks_read": 0, "tup_returned": 875, "tup_fetched": 14, "tup_inserted": 0, "tup_updated": 0, "tup_deleted": 0, "sessions": 0}
```

</details>
