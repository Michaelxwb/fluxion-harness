---
{"description":"人工验收场景","requirement":"background-task-reliability"}
---

# 后台任务执行稳定性与生产版本对齐 验收场景

> 人工验收清单，不是 E2E 代码或测试注册表。编号供 PRD/design/Task 引用；步骤为可观察操作与期望结果。

## S-01 沙箱正常执行不泄漏僵尸

- **负责**：TASK-001
- **前置**：
  - Linux 环境已有可用 bwrap（本地 Docker `fx-sandbox-test:local` 或生产同版镜像）。
  - 可统计容器/节点 UID 10001 下 zombie 与进程数。
- **步骤**：
  1. 记录执行前 `ps -L -U 10001 -o stat=,comm=` 中 `Z` 数量。
  2. 连续执行 10 次正常沙箱命令（workspace 或 Skill）。
  3. 再次统计 zombie 数量与进程树。
- **期望**：
  - 每次执行正常返回；执行后 zombie `bwrap` 数量不增加（保持 0 或执行前基线）。
  - 业务命令作为沙箱内 PID 1 运行，外层 monitor 已回收，无残留后代进程。
- **实际结果**：**本地通过（真实 Docker bwrap 复跑；生产节点 UID 10001 未统计）**（2026-12-19 复跑 `test_e_02.py` + `test_sandbox_runner.py` **25 passed in 22.77s**，真实 `fx-sandbox-test:local` bwrap 覆盖正常/超时/取消/输出超限/准备阶段取消/proc 读取失败/父进程退出/PID1 终止，无 zombie/遗留后代；证据 `evidence/btr-s01-e01-bwrap-rerun-0070.txt`。生产节点 UID 10001 人工统计仍需生产环境）

## E-01 沙箱异常回收与边界故障注入

- **负责**：TASK-001
- **前置**：
  - 准备可触发超时/取消/输出超限及异常后代行为的测试命令。
- **步骤**：
  1. 依次执行：超时、取消、输出超限、内层进程尚未建立时取消、`/proc` 子进程读取失败、后代 setsid 脱离进程组、业务进程作为 PID 1 被终止。
  2. 每次后检查本地进程树与 UID zombie 数。
  3. 验证 `start_failed`/`execution_started=False` 与 bwrap 启动失败日志仍可观察。
- **期望**：
  - 所有场景无残留后代、无新增 `bwrap`/命令 zombie；父进程可继续执行下一条命令。
  - 启动失败仍按原语义标记并记录 warning；正常路径无新增 `/proc`/IO。
- **实际结果**：**自动化通过**（同组 25 passed；覆盖超时/取消/输出超限/准备阶段取消/proc 读取失败/父进程退出/业务 PID1 终止，启动失败 warning 由 `test_sandbox_runner.py` 覆盖）

## S-02 Worker 失败任务证据在诊断/导出中可见

- **负责**：TASK-002
- **前置**：
  - 真实 PostgreSQL、Worker 与 Console 导出环境；一个非零退出且缺失失败信封的 Skill 与一个含失败信封的 Skill。
- **步骤**：
  1. 分别执行两个 Skill 任务并等待终态。
  2. 打开 Console 任务诊断并导出链路分析包。
  3. 检查 `task_event` payload、报告/导出中的错误码、失败层、exit code、截断标记与脱敏 stderr 预览。
- **期望**：
  - 两类失败均带明确错误码；缺失信封判 `SKILL_OUTPUT_CONTRACT_VIOLATION`，存在信封透传 code/message/retryable。
  - 导出与诊断展示失败证据；证据构造失败时只降级并告警，不导致终态写入失败；正常路径无额外 SQL/事务。
- **通过（自动化工件 + 既有真实任务 Console API/页面/导出补验）**：`execution_outcomes`/`worker_leases`/`task_events`/Console diagnosis/export 等 127 passed；2026-12-19 在真实 Console 补验两类既有真实失败任务：`6561d4db` 缺失失败信封 → `FAILED/SKILL_OUTPUT_CONTRACT_VIOLATION`（timeline `exit_code=1`、`failure_layer=CONTENT`、`evidence_preview` 可读，导出 `task-6561d4db-...-failed.json`，event_count=2/complete=true），`4cb030a4` 携带失败信封 → 透传 `FAILED/SKILL_EXECUTION_FAILED` / `接口返回 HTTP 503`，导出含失败证据；Console 任务详情页面显示失败原因（截图 `evidence/btr-s02-console-failed-task-0070.png`）。证据 `evidence/btr-s02-failed-console-0070.txt`、`btr-s02-failed-export-0070.json`、`btr-e02-failed-envelope-console-0070.txt`；复用既有真实样本，未新建 Skill。

## E-02 崩溃回收失败事件可追溯

- **负责**：TASK-002
- **前置**：
  - 真实 PostgreSQL；构造 RUNNING 且 lease 已过期（模拟 Worker crash）、同时满足崩溃回收前置条件的 Task：非 BATCH、`cancel_requested=false`、`deadline_at > now`、`attempt < max_attempts`、冻结 `retry_safety` 为 `NON_RETRYABLE`（含未声明/未知）、崩溃导致结果不确定。
- **步骤**：
  1. 触发维护回收 `reclaim_expired`。
  2. 查看 Task 终态与 FAILED TaskEvent payload。
  3. 导出任务链路分析包。
- **期望**：
  - 在上述前置条件下终态为 `FAILED(TASK_RESULT_UNVERIFIED)`；FAILED 事件含 `error_code` 与必要摘要；导出可定位回收失败原因，不再只有空失败候选；不改变既有回收安全策略与优先级（取消/deadline/attempt 耗尽/BATCH/retry safety 分支保持原语义）。
- **通过（真实 PG 手工构造过期 RUNNING task + 真实 Worker reaper + Console 导出，2026-12-19）**：`worker_leases`/`run_reaper`/`run_service` 组件覆盖；在真实 PG 克隆真实 SKILL 任务快照（`retry_safety=NON_RETRYABLE`、非 BATCH、`cancel_requested=false`、deadline 未来、attempt=1/max_attempts=5、lease_owner=`uat-e02-expired-owner`、`lease_until` 过去 10 分钟）为过期 RUNNING task `be19dc0f-...`。真实 dev Worker reaper 约 12s 内将其置 `FAILED/TASK_RESULT_UNVERIFIED`（error_message `crash recovery cannot confirm the external effect; result requires verification`），写入 `task_event` FAILED（payload 含 error_code/error_message）；Console API 详情/导出 `task-be19dc0f-...-failed.json` complete=true，timeline FAILED 可见。证据 `evidence/btr-e02-manual-crash-reclaim-console-0070.txt`/`...export-0070.json`；合成任务行/事件测后已删除。既有真实崩溃回收任务 `7cb22974-...` 导出补验见 `btr-e02-unverified-console-0070.txt`/`...export-0070.json`。

## S-03 既有修复复查：workspace 平台会话与 blocked 展示

- **负责**：TASK-003
- **前置**：
  - 当前代码或含 `7db95b2b` 的 worker/console 镜像；真实或测试平台凭据；一个 `record_result(blocked)` 的 Agentic 任务。
- **步骤**：
  1. 在定时/Worker Agentic 任务中执行 `execute(target="workspace", platforms=["mssp"], command="session-manager list-platforms")` 及 `get-state --platform mssp`。
  2. 检查 `INTERNAL_SERVICE_TOKEN` 缺失时的 fail-closed 行为。
  3. 执行 `record_result(blocked)` 任务并从 Console 查看/导出报告。
- **期望**：
  - 有效配置下 workspace 能取得 session-manager/登录态；缺 token 时明确不可用而非静默无会话。
  - blocked 任务业务状态在任务中心/导出可见，不再被显示为“成功无失败”。
- **通过（本地 fake-business-platform 真实会话 + workspace session-manager + blocked 页面/导出，2026-12-19）**：`workspace_assembly`/`workspace_shell_tool`/diagnosis/export 等 127 passed；`test_session_manager.py` **4 passed**、workspace shell/assembly 根相关 **25 passed**、blocked 导出语义 **1 passed**。真实链路补验：启动 `tools/fake-business-platform/services.sh start platform`（dev 18080，Console `project_platform smoke_platform` → `http://127.0.0.1:18080`，adapter `mss-session`，用户凭据 ACTIVE）；① WebChat 调用 `smoke-platform-sample` Run `16cbee82` `COMPLETED`：skill exit_code=0，health code 0、ping code 0、targets 3 项，traceId 与请求头一致，runtime 日志出现 `mss_session_request platform=smoke_platform stage=csrf/login`；② WebChat 让 Agent 调用 `execute(target="workspace", platforms=["smoke_platform"])` Run `e4064b1c` `COMPLETED`：`session-manager list-platforms` 返回 `smoke_platform available=true/authentication=session`，`session-manager get-state --platform smoke_platform` 返回 `status=ready/authenticated=true/resolution=authenticated` 与 `sessionStateFile`，两命令 exit_code=0/stderr 空，stdout 不回显 cookie。blocked 任务 `3a34cd7a` 真实 Console 详情显示「业务结果 受阻」，导出 `result_status=blocked`、insight `BUSINESS_ATTENTION`；截图 `evidence/btr-s03-console-blocked-task-0070.png`、`evidence/btr-s03-workspace-session-manager-0070.png`；证据 `evidence/btr-s03-workspace-session-manager-real-0070.txt`、`btr-s03-blocked-console-0070.txt`/`btr-s03-blocked-export-0070.json`。缺 `INTERNAL_SERVICE_TOKEN` 的 fail-closed 分支由现有守卫/组件测试覆盖，未另起无 token Runtime 进程手测。

## S-04 Skill 失败信封与推送配置收口

- **负责**：TASK-004
- **前置**：
  - 已退役/升级旧 `wecom-poc-push` v1.0.0 绑定；已为 `82ba217e` 对应助手配置推送参数（管理员操作）。
- **步骤**：
  1. 用合规失败信封/缺失信封/最后 JSON 非失败信封样例运行 Skill。
  2. 重跑 `wecom-poc-push` `action=groups`。
- **期望**：
  - 平台严格区分 `NOT_CONFIGURED` 业务失败与 `SKILL_OUTPUT_CONTRACT_VIOLATION`，不放宽缺失信封判定。
  - 82ba 配置补齐后不再返回 `NOT_CONFIGURED`；旧 v1.0.0 不再被调度。
- **实际结果**：**自动化通过（组件）**（`outcome_parser`/`execution_outcomes` 等 127 passed 组内；`wecom-poc-push` 旧 v1.0.0 与生产助手配置收口未在 dev 实测）

## S-05 生产维护窗口升级 0067→0070 与交付 cutover

- **负责**：TASK-005
- **前置**：
  - 维护窗口已批准；生产库备份与恢复点可用；旧定时任务/交付盘点脚本可用；目标镜像包含本需求提交。
- **步骤**：
  1. 发布公告，停新请求/定时任务领取/任务领取/旧投递执行，排空在途并确认无活跃执行。
  2. 备份数据库并校验；盘点旧定时任务并停用不兼容历史任务（保留历史记录）。
  3. 按顺序执行 `0068 → 0069 → 0070` 迁移并验证 `alembic_version=0070`、历史可查。
  4. 准备完整生产租户清单，以相同 `--dsn` 与重复 `--tenant` 参数运行 `scripts/delivery_cutover.py` 只读盘点，并检查 JSON 报告 `ambiguous` 字段（不只检查退出码）；`ambiguous` 为空时以同一租户范围 `--apply`，随后再跑一次只读复核并核实不确定行；归档报告不得含 DSN/凭据。
  5. 统一部署最新 runtime/worker/console-platform；在真实定时调度与外部投递保持暂停/隔离的前提下，用隔离测试租户/目标完成冒烟（不得产生真实外部发送或触发线上定时任务）；若现有部署无法独立隔离，则不启动真实投递服务，在启动前完成冒烟并设回滚判定点。
  6. 冒烟通过后恢复调度、投递与流量；用户通过 `/new` 新会话；按新版本重建定时任务并补跑缺失窗口，记录无副作用确认。
- **期望**：
  - 迁移成功、历史执行/审计/产物可查；旧定时任务不再触发；cutover 覆盖完整租户范围、`ambiguous` 为空且 apply 后只读复核一致、无重复外发、归档报告无凭据；无旧调度兼容/双写/双调度机制。
  - 冒烟期间无真实外部副作用（或记录启动真实投递服务前的回滚判定点）；节点 zombie 为 0、workspace 登录态与 blocked 展示正常；补跑结果有记录。
- **实际结果**：**未执行（生产维护窗口阻塞）**（需批准窗口、备份、旧镜像和完整生产租户清单；本地 31 个迁移测试通过，但不能替代生产 0067→0070 切换、cutover 盘点/apply 与复核）

## E-03 维护窗口迁移/冒烟失败时的回滚判定

- **负责**：TASK-005
- **前置**：
  - 在测试/演练环境模拟迁移或冒烟失败；数据库备份与旧镜像可用。
- **步骤**：
  1. 在未开放生产写入/真实外部发送前触发迁移或隔离冒烟失败。
  2. 按预案恢复数据库备份并回上一版本镜像；记录判定时间点与数据影响。
  3. 另模拟“已发生真实外部发送后”的回滚请求，检查是否先执行外发对账/去重并记录。
- **期望**：
  - 在开放写入/真实外部发送前可回滚到备份+旧镜像；无法隔离外部投递时以启动真实投递服务之前为明确回滚判定点。
  - 一旦已发生真实外部发送，回滚必须对已发生外发对账/去重，不能仅靠数据库恢复，不声称仅回滚镜像即可（0070 不可逆）。
- **实际结果**：**未执行（演练环境阻塞）**（回滚/外发对账需隔离演练环境；迁移测试通过仅作本地参考）

## S-06 DB 瞬时故障有限快速恢复

- **负责**：TASK-006
- **前置**：
  - 真实 PostgreSQL 与 Runtime 执行槽环境；可控注入首次终态写入瞬时连接失败、第二次成功。
- **步骤**：
  1. 让一个 Run 正常完成或业务失败，在首次终态提交注入瞬时 DB 失败。
  2. 观察终态写入、重试次数/耗时、心跳与执行槽释放；记录固定总预算实测上界（覆盖首次尝试 + 唯一重试 + 连接池等待 + DB 执行 + 锁等待 + 必要取消清理）。
  3. 重放“提交已成功但响应丢失”场景。
  4. 在正常路径（正常完成/WAITING 挂起/心跳续租）统计 SQL/Redis 调用次数与实测延迟，与改动前基线对比。
- **期望**：
  - 最多一次快速重试成功落真实 COMPLETED/FAILED 终态；事件/消息/admission 不重复；本地槽释放；实测总预算上界记录在验收证据中。
  - 正常路径 SQL/Redis 调用次数与延迟不劣于基线；业务操作不增加重试/重放；提交已成功重放幂等返回既有终态；未引入异步后台结算/新表/后台任务。
- **通过（真实 PG 故障注入 + 自动化）**：临时 PostgreSQL trigger 对真实 WebChat Run `dc92cdec-...` 首次终态 UPDATE 抛 `08006` 一次；`run_terminal_retry` attempt=1 后重试成功，Run `COMPLETED`、通知 1 条、admission 释放，事件无重复；原 90 passed 组仍通过；证据 `btr-s06-e04-db-injection-0070.txt`

## E-04 DB 持续故障时本地槽与 PG 准入额度边界

- **负责**：TASK-006
- **前置**：
  - 多槽并发 Run（达到 Runtime 执行槽上限）注入连续终态 DB 失败；准备不同用户、同一用户达开放上限、租户达上限三类账号。
- **步骤**：
  1. 连续终态失败后记录本地执行槽释放时间与 Run 状态。
  2. DB 恢复后立即发送：不同用户新请求、同一用户达上限请求、租户达上限请求。
  3. 等待 Reaper 回收过期 Run 后重试限额用户请求。
- **期望**：
  - 所有本地槽在固定时间预算内释放，不等待租约过期、无重试风暴；不同用户（有额度）可立即执行，验证新用户执行延迟。
  - 同一用户达上限/租户达上限在 Reaper 释放 PG 准入额度前仍返回 `RUN_CAPACITY_EXCEEDED`；Reaper 释放后可执行，准确记录此边界，不承诺本地槽释放等于 PG 准入释放。
- **通过（真实连续故障注入 + 多用户/租户额度边界，2026-12-19）**：dev 0070 真实 Console/WebChat/Worker/Runtime/PostgreSQL；临时将 `capacity.max_open_runs_per_tenant` 降为「既有未释放行(2)+2=4」、用户上限保持 2，临时 PG trigger 对 `UAT-E04-` Run 的终态 UPDATE 连续抛 `08006`。用户 A 两并发 Run `9b18a5bf`/`728eea67` 均 RUNNING、用户计数=2；局部执行终态写失败并记录 `run_terminal_retry`，Run 保持 RUNNING、PG 准入仍占用。随后同用户 A 新请求返回 HTTP 429 `RUN_CAPACITY_EXCEEDED`（用户上限），不同临时用户 B 返回 HTTP 429 `RUN_CAPACITY_EXCEEDED`（租户上限），被拒请求均未创建 Run。删除 trigger 后 reaper 于 17:07:45Z 将两 A Run 置 `FAILED/RUN_ABANDONED` 并释放 PG 准入（17:06:22 创建，约 83s；用户 A 计数归 0）；释放后 B 新请求 202 受理（95ms）并 `COMPLETED`，事件 seq 1..10 连续。测试后平台设置恢复 revision 45（tenant cap 2000）、trigger schema 已删、临时用户 B1/B2 的 token/grant/session/用户及运行数据已清理；A Run 保留为 FAILED 证据。证据 `evidence/btr-e04-quota-boundary-0070.txt`。

## E-05 唯一结算意图与心跳失败停止执行

- **负责**：TASK-006
- **前置**：
  - 可控故障注入：continuation 准备阶段延迟、心跳确定失权、心跳恢复预算耗尽、业务成功后 COMPLETED 终态两次失败、正常 WAITING 挂起与终态提交后并发心跳返回未续租。
- **步骤**：
  1. 在 continuation 准备阶段验证持续续租。
  2. 分别模拟心跳失权与心跳恢复预算耗尽，观察执行任务、子进程与槽释放。
  3. 模拟业务成功后 COMPLETED 首次 + 唯一重试均失败，观察是否再次进入 FAILED 结算。
  4. 分别让正常 COMPLETED/FAILED 提交与 WAITING_TOOL/WAITING_INPUT 挂起先清除 lease，再让并发心跳返回未续租（False/无匹配行），观察是否取消完成协程、重分类结果或产生额外结算/新 PG 查询。
- **期望**：
  - 心跳覆盖完整准备阶段；失权/心跳耗尽停止新增外部操作并取消回收本地执行，确认结束后释放槽，不调用 `_finalize_failed`、不写入终态。
  - 每个 execution epoch 最多一个终态意图（正常挂起/主动交还/失权允许零个）；成功提交失败不被外层重新分类为 FAILED，不产生额外结算次数；不新增持久化状态/后台任务。
  - 正常挂起后心跳按主动交还处理：结束心跳/本地执行段、不写终态、不释放 PG 准入；终态提交后并发心跳 False 按已完成处理：不取消协程、不重分类为失败、不额外结算、不新增 PG 查询。
- **通过（真实失权注入 + 真实 PG 定向回归；槽计时数值未额外仪表化）**：真实 Run `aace91fb-...` 运行中篡改 DB `lease_owner` 后旧执行未续租/未写工具结果/未写终态；reaper 后续置 `FAILED/RUN_ABANDONED` 写 1 条 RUN_FAILED/通知并释放准入；2026-12-19 复跑 `test_run_leases.py` + `test_capacity_webchat_clock_lease.py` + `test_run_service.py` + `test_finalize_failed_append_many.py` **72 passed in 51.46s**，覆盖心跳瞬时重试、持续失败有界停止执行、心跳 false/超时/延迟决策、失权取消、续租行锁跨租约与终态 fencing/CAS/重放；证据 `btr-b01-b02-e05-realpg-rerun-0070.txt`、`btr-e05-lease-loss-injection-0070.txt`；explicit slot release timing gauge 未单独记录。

## B-01 续租在行锁等待跨越租约/绝对期限时不得复活

- **负责**：TASK-007
- **前置**：
  - 真实 PostgreSQL 两连接；目标 Run 处于 RUNNING，租约与 absolute deadline 均仍有效（另测 deadline 分支）。
- **步骤**：
  1. 事务 A 对 `runtime.run_record` 目标行 `FOR UPDATE` 持锁。
  2. 事务 B 在租约仍有效时调用 `renew_execution`，确认 B 正在等待 A 的行锁（非立即返回）。
  3. 让 PG 实际时间跨过 `lease_until`（另测跨过 `deadline_at`）。
  4. A 释放锁后观察 B 返回值与行字段。
- **期望**：
  - B 取得锁后按 PG 实际时间判定已过期，返回未续租（False），`lease_until/heartbeat_at/update_time` 未被续到未来；保持单次数据库往返；不依赖全局替换时间函数。
- **通过（真实 PG 两连接自动化 + 组件；2026-12-19 定向回归 72 passed）**：`test_b235_renew_lock_wait_does_not_resurrect_expired_lease_or_deadline` 等针对性真实 PG 测试 25 passed（`btr-b01-b02-e05-realpg-tests-0070.txt`，测试内 A 连接 `FOR UPDATE` 持锁、B 经真实连接 wait 到跨 lease/deadline 后返回 false 且租约未改写）；未另行手写双 psql 会话录屏

## B-02 终态 SQL fencing、CAS 落败与提交重放

- **负责**：TASK-007
- **前置**：
  - 真实 PostgreSQL；可分别模拟“加锁前 owner/epoch 切换”与“持锁期间 lease 自然过期”；模拟终态提交成功但连接返回错误。
- **步骤**：
  1. 先让 owner/epoch 在终态收尾加锁前切换，再执行 `_finalize_run`/`_finalize_failed`。
  2. 另在终态收尾持锁期间等待 lease 自然过期，再执行终态 UPDATE。
  3. 让 CAS 返回 0 且行仍为 RUNNING，检查是否合成终态事件。
  4. 模拟提交已成功但客户端收到连接异常后重试。
  5. 检查 `lock_run_source`/claim 的锁次数与按顺序、`reap_abandoned_runs` 列读取。
- **期望**：
  - 两种 fencing 失败场景均 0 行更新，无事件/通知/admission 释放；CAS 落败且仍 RUNNING 返回失权语义而非合成成功/失败事件。
  - 提交成功重放幂等返回既有终态，不重复事件/消息/准入释放；PG 时钟一致、锁序保持、无整行大列读取。
- **通过（真实 PG 自动化 + 组件；2026-12-19 定向回归 72 passed）**：`test_finalize_with_lost_terminal_cas_does_not_crash`、`test_finalize_run_fences_lease_expiry_after_ensure`、`test_finalize_rejects_owner_or_epoch_switched_before_lock`、`test_finalize_run_replays_after_commit_response_lost`、`test_b106_terminal_cas_and_canonical_event_are_atomic` 等 25 passed（`btr-b01-b02-e05-realpg-tests-0070.txt`）；未另做手工双连接截屏

## 自动化/本地复跑摘要（2026-12-18 13:06–13:26）

原始日志：[runtime-pg evidence/acceptance-0070/README.md](../../2026-12-16/runtime-pg-io-reduction/evidence/acceptance-0070/README.md)。

- **S-01 / E-01 沙箱**：**自动化通过**（Docker `fx-sandbox-test:local` 真实 bwrap，25 passed，含正常/超时/取消/输出超限/准备阶段取消/proc 读取失败/父进程退出/PID1 终止，无 zombie/孤儿）。
- **S-02 / E-02 / S-03 / S-04 Worker+Console**：**自动化通过/组件层**（127 passed，execution_outcomes/worker_leases/task_events/diagnosis/export/workspace assembly/shell/outcome parser）；2026-12-19 已补验 S-02/E-02 真实 Console 页面/API/导出、S-03 本地 `fake-business-platform` 真实会话与 workspace `session-manager`、blocked 页面/导出；S-04 `wecom-poc-push` 生产配置仍未执行。
- **S-06 / E-04 / E-05 / B-01 / B-02 Runtime/DB 恢复**：**自动化通过/组件层**（90 passed，run_service/run_reaper/clock lease/slots/checkpoint folding/finalize append_many）；2026-12-18/19 已补验 S-06/E-04 真实 PG trigger 注入、E-04 多用户/租户边界、E-05 lease_owner 失权及真实 PG 组件 25 passed；E-05 确定性心跳预算耗尽/槽计时与 B-01/B-02 手工双连接录屏未另做。
- **S-05 / E-03 维护窗口与回滚**：**未执行（环境阻塞）**——本地 31 个迁移测试通过；dev 0070 `delivery_cutover.py` 只读盘点 `legacy_pending=0/ambiguous=[]/superseded_candidates=1` 已留档；生产 0067→0070 升级、cutover 盘点/apply、备份回滚仍需批准维护窗口/旧镜像/完整租户清单。
- **企微桌面会话**：2026-12-18 22:35–23:24 CST 曾停在二维码登录界面；用户于 23:24 重新登录后，BL-DEL-53 四步真实企微补跑已通过（见 `runtime-pg-io-reduction.wecom-uat-report.md` §19）。
