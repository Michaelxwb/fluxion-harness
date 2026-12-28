# TASK-002 · Worker 并发提交与回执核账

2026-12-28 · [任务说明](database-sql-performance.md#task-002-修复-worker-并发创建误返执行现态和重复唤醒)

同一工作区先运行新增回归捕获故障，再修复 Worker 并复跑。原版基于 `bdbfcee14`，按 `api/tasks.py`、`application/submissions.py`、`application/task_service.py` 顺序，原始 Git 对象为 `ddf0d7f0e`、`5dc067867`、`591ce3b2c`，修复后为 `52262fc5e`、`f44ade55e`、`2b5d36118`。唯一冲突判定复用 `muad_common.db_errors.is_unique_violation`。

## 复现方法

在独立 PostgreSQL 15 和 Redis 6.2.20 上运行 `tests/agent_worker/test_api.py::test_concurrent_task_post_replays_first_receipt_and_publishes_once`。真实 HTTP 请求 B 在首次回执预读未命中后暂停，A 在另一条连接上提交。用两个不同的 PostgreSQL 后端进程核实连接隔离。部分用例由 `TaskClaimer.claim_one` 领取 A，确认任务已进入 RUNNING，再恢复 B。最后按 A 的原请求串行重放一次。所有用例均携带 WEBCHAT 投递目标。

| 时序 | 修复前 SQL 次数 | 修复后 SQL 次数 | 修复前 B | 修复后 B | Redis 提示次数变化 |
|---|---|---|---|---|---|
| 同键同体，无操作，未领取 | 17 / 8 / 1 | 15 / 6 / 1 | QUEUED | QUEUED | 2 → 1 |
| 同键同体，含操作，已领取 | 21 / 11 / 1 | 19 / 9 / 1 | RUNNING | QUEUED | 2 → 1 |
| 同键异输入，无操作，已领取 | 17 / 8 / 1 | 15 / 4 / 1 | 409 | 409 | 1 → 1 |

每格依次统计 A、B、串行重放。A 和串行重放都返回 QUEUED。异输入原版已正确拒绝，该行减少的语句来自提前识别身份不匹配和移除重复保存点。

用 `tests.sql_capture.capture_sql` 记录 SQLAlchemy 的 `before_cursor_execute`，包含保存点创建、回滚、释放及触发约束冲突的语句。驱动提交、另窗领取和核账查询不计入。Redis 只计该 Worker 成功执行的实际 PUBLISH。每个时序各采一次，数据仅说明该路径的语句和提示次数。整版吞吐、尾延迟、数据库逻辑块和 CPU 仍需单独采样。

## 正确性与故障边界

- 成功竞争和串行重放的响应数据逐字段等于首份回执。每租户核实一条执行、一条 QUEUED、一条投递、一份回执，提供原操作时仅该操作关联同一任务。
- 已有执行但没有回执时，分别验证带和不带原操作的请求。错误用户、输入、助手或操作身份不得冒领。原请求首次登记仅提示一次，串行重放无提示。
- 进程内 HTTP 故障用例在写入执行、排队事件、投递、操作关联、回执后分别抛错。检查上述记录及投递路由全部回滚，重试成功。另测目标唯一键冲突后赢家不可见，以及已有赢家同时发生其他非空约束错误，两者都保留原异常。
- 在首个请求提交前中断或提交后丢失响应，已有竞争请求和后续重放取得同一份回执。提示故障时，后续轮询仍可领取且重放不会再提示。

## 已有普通执行首次补登记

补测时先由 `TaskService.create` 单独提交执行，省去回执和 Runtime 操作。对同一幂等键分别修改 WEBCHAT 会话、模型键、预算上限。模型用例保留旧请求哈希，预算用例重新计算哈希。三种请求在 `task_service.py` 的中间版本 `f28571cbe` 均返回 200，修复后均返回 409 和 `IDEMPOTENCY_MISMATCH`，仅执行两条 SELECT，没有写入和提示。原请求随后仍能登记原执行并提示一次。

- 普通任务按首次冻结的超时和出站设置重建有效快照并核对持久化哈希。测试在创建和重试之间改变平台设置，原请求仍返回首次快照哈希。普通任务未保存平台覆盖前的原始值，只能核对有效执行内容。存在回执或已绑定 Runtime 操作时，继续核对完整请求指纹。
- 无路由请求不读取路由表。带路由的普通请求保留租户、幂等键、未删除查重条件，同一条执行查询按原路由 ID、租户和用户投影路由指纹。两种请求补登记均只查询回执、执行各一次。若另一连接在查重后先行提交，直接核对已解析的路由 ID。异路由竞争返回 409，保存点回滚临时路由，无回执和提示，原请求仍能正常登记。
- 在独立测试库对实际查重语句执行 `EXPLAIN (ANALYZE, BUFFERS)`。单条执行样本中，改用未命中的键时路由子计划显示 `never executed`，命中时执行一次，路由子计划命中两个共享缓冲块。含 Runtime 操作的请求未生成该子查询。重测上表三个时序的 SQL 次数均不变。缓冲块结果只反映小样本，不能外推到整版负载。

专项运行覆盖 `tests/agent_worker/` 下的 `test_api.py`、`test_task_service.py`、`test_submission_idempotency.py`、`test_runtime_operation_races.py`、`test_worker_wakeup_loops.py` 和 `tests/agent_runtime/test_task_handoff.py`，共 93 项通过，零跳过。三个 Worker 源文件通过 mypy，改动的源码及测试文件通过 Ruff。
