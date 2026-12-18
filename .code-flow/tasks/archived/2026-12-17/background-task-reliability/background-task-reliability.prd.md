# PRD: 后台任务执行稳定性与生产版本对齐

> **文档编号**: PRD-20261217-01
> **文档版本**: v0.1
> **创建日期**: 2026-12-17
> **状态**: 草稿

## 2. 背景与目标

> 来源问题文档：`/Users/jahan/Downloads/数据库问题：.md`（2026-12-15 至 2026-12-16 Agent Run 异常中断问题排查报告）。

### 2.1 问题陈述

2026-12-16 至 2026-12-17 线上连续出现后台任务失败与沙箱启动失败，排查五个导出包（`fcfa6886`、`e84337b7` 成功包，以及 `b353a13e`、`82ba217e`、`9fefb93a` 失败包）和节点线程数后确认以下问题：

| 编号 | 问题 | 证据 |
|---|---|---|
| P-01 | `bwrap` 每次执行泄漏 1 个 PID 1 reaper 僵尸；同一节点 UID 10001 的 `RLIMIT_NPROC=4096` 被耗尽后所有沙箱启动报 `bwrap: Can't fork for pid 1: Resource temporarily unavailable` | 节点 `ps -L -U 10001` 为 4094/4094/2565；`e84337b7` 14 次 workspace + 4 次 skill 调用全部 bwrap EAGAIN；本地 Linux 容器复现每跑一次新增一个 `bwrap` zombie |
| P-02 | 线上镜像版本落后：`muad-agent-runtime` / `muad-agent-worker` 镜像为 `1.0.0.2612121109release-20261030`（2026-12-12 11:09 构建），早于本地 `7db95b2b`（2026-12-13）等提交 | `fcfa6886`/`b353a13e` 出现旧版报错 `workspace target does not accept ['input']`，`execute` schema 无 `platforms`；导出报告缺少 `result_status`/业务结果展示 |
| P-03 | 定时 Agentic 任务在旧版 worker 的 workspace 中取不到 `session-manager`/登录态 | `fcfa6886` 26 次工具成功/3 次错误、`b353a13e` 多轮寻找 `session-manager`；本地当前代码（`7db95b2b` 后）测试可通过 |
| P-04 | `b353a13e` 在原 worker 于 tool 启动后失联，租约过期被回收为 `TASK_RESULT_UNVERIFIED`；日志已不可得，崩溃原因未定 | seq 90 14:07:52 启动 `find` 后无完成事件；14:08:48 回收失败；包内无 Pod/容器/进程退出证据 |
| P-05 | 两个标成 `COMPLETED/SUCCEEDED` 的任务实际业务为 `blocked`，旧版 Console 导出把它们显示为“未发现失败节点” | `fcfa6886`/`e84337b7` 的 `result.result_status="blocked"`，正文明确失败/阻塞 |
| P-06 | Skill 失败现场不可观测：`TaskOutcome.evidence_preview`、`output_truncated`、`failure_layer`、`exit_code` 未持久化到 Task 事件/失败证据；崩溃回收 FAILED 事件无 `error_code` | `9fefb93a` 导出包无 stderr/exit code/失败证据，无法定位具体脚本异常 |
| P-07 | `wecom-poc-push` v1.0.0 非零退出但没有按约定在 stderr 末尾输出失败信封，被正确判为 `SKILL_OUTPUT_CONTRACT_VIOLATION`；v1.3.1 已能输出规范 `NOT_CONFIGURED` 信封但该助手缺少推送配置 | `9fefb93a`、`82ba217e` |
| P-08 | 既有修复需要代码复查：此前 1024→4096 上限改动未能消除泄漏；本地已有 `7db95b2b` 的 workspace 平台会话与 `blocked` 结果展示修复但未发布 | `3b903c18`、`e52daa65`、`7db95b2b`、线上镜像 tag |
| P-09 | PostgreSQL 恢复期间（DBA 侧处理）Runtime 心跳续租与失败终态写入都依赖 DB：`_finalize_failed` 再次失败后主执行协程退出并取消心跳，Run 保持 RUNNING，租约过期被回收为 `RUN_ABANDONED`，真实失败原因丢失；当前本地 HEAD 仍存在该链路 | `/Users/jahan/Downloads/数据库问题：.md` §7；`run_service.py` `_renew_lease_loop`/`_stream_run`/`_finalize_failed`；`async_tools/supervisor.py` |
| P-10 | 终态收尾 SQL 存在 fencing/时钟/精简问题：`_finalize_run`/`_finalize_failed` 的 UPDATE 只按 `id+status=RUNNING`、缺少 `tenant_id/is_deleted/owner/epoch/lease_until` 栅栏（ensure 检查后还要经过多个查询，租约可能过期）；混用 `statement_timestamp()`、`now()` 与 Python `datetime.now(UTC)`；CAS 落败时可能把仍 RUNNING 的行交给 `_terminal_event` 合成终态；`lock_run_source` 每次 3 条 `FOR UPDATE` 且 claim 重复锁 Conversation；`_terminal_event` 缺 tenant/is_deleted 过滤；`reap_abandoned_runs` 读取整行 ORM | `run_service.py:4338/4349/4594/4611/4709`；`tool_result_receipts.py:45`；`continuation_service.py:502`；`run_submission.py:267`；`async_tools/operations.py:272` |

### 2.2 目标与价值

- 消除 `bwrap` 僵尸泄漏，使沙箱执行正常/超时/取消均不累积僵尸，节点 UID 10001 线程数保持稳定。
- 补齐后台任务失败证据与终态诊断，避免 `TASK_RESULT_UNVERIFIED`/`SKILL_OUTPUT_CONTRACT_VIOLATION` 只能靠已丢失日志排查。
- 复核已存在的相关修复并确保生产镜像包含正确版本，使定时巡检任务能取得登录态、正确执行并显式暴露阻塞结果。

## 4. 功能需求

### 4.1 功能清单

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源用户故事 |
|---|---|---|---|---|
| FEAT-01 | 沙箱僵尸进程修复 | 修复 `bwrap` PID 1 reaper 僵尸泄漏与超时/取消终止回收，配套真实 bwrap 回归测试 | P0 | US-01 |
| FEAT-02 | 后台任务失败证据补齐 | 持久化执行失败证据与终态事件错误码，避免失败现场丢失 | P0 | US-02 |
| FEAT-03 | 既有修复代码复查 | 复查 4096 上限改动、Worker workspace 平台会话/blocked 结果展示及租约回收相关既有代码 | P0 | US-03 |
| FEAT-04 | Skill 失败信封与配置收口 | 退役/修复旧版 `wecom-poc-push` 输出合同，补齐推送配置，锁定失败信封回归 | P1 | US-04 |
| FEAT-05 | 生产版本对齐与发布验收 | 维护窗口内停止新请求/调度领取并排空在途，备份数据库，盘点并停用不兼容历史定时任务，按 0067→0068→0069→0070 直接迁移，统一部署最新 runtime/worker/console-platform，验证后恢复流量（用户 `/new` 新会话）；不做旧版本兼容/双写/双调度 | P0 | US-05 |
| FEAT-06 | DB 瞬时故障下的快速恢复与执行资源保护 | 终态成功/失败最多一次快速重试、心跳短暂快速恢复，次数/总时间严格有界并实测上界；失败快速释放本地执行槽/连接/上下文（PG 准入额度由终态事务/Reaper 释放），不等待 DB 恢复至租约过期；每个 execution epoch 最多一个终态意图（正常挂起/主动交还/失权允许零个）、正常挂起/已提交终态与心跳未续租竞态按主动交还处理；心跳覆盖准备/执行；正常路径 SQL/Redis 调用与延迟不劣于基线；不引入异步结算/新持久化/Redis Run 租约 | P0 | US-06 |
| FEAT-07 | 终态收尾 SQL fencing、时钟与精简 | 补齐终态 UPDATE 的 tenant/owner/epoch/lease 栅栏，统一 PG 时钟，修正 CAS 落败处理，精简重复锁、重复终态代码与过宽查询 | P0 | US-07 |

#### FEAT-01: 沙箱僵尸进程修复

- **描述**: `packages/agent-core` 的 bwrap 调用改为 `--as-pid-1`，异常终止时回收内层进程组；正常、超时、取消后 Pod PID 1 下僵尸数为 0。
- **验收标准**:
  - [ ] 本地真实 bwrap 测试连续执行不新增僵尸，超时/取消后也无僵尸；
  - [ ] 现有 bwrap 启动失败分类、日志与进程树回收语义不退化；
  - [ ] 单元测试与真实 bwrap 回归测试通过。

#### FEAT-02: 后台任务失败证据补齐

- **描述**: Worker 将 `Skill`/Agentic 失败证据（stderr 预览、截断、失败层、退出码）与崩溃回收错误码与既有 TaskEvent 同事务写入，并在 Console 诊断/导出中读取展示；证据提取/裁剪/脱敏构造失败时降级（告警/指标）而不使终态事务失败，正常路径零新增 SQL/事务。
- **验收标准**:
  - [ ] `SKILL_OUTPUT_CONTRACT_VIOLATION` / `SKILL_EXECUTION_FAILED` 等失败事件带失败证据预览；
  - [ ] 崩溃回收 FAILED 事件包含 `error_code`；
  - [ ] Console `execution_diagnosis`/`execution_export_view`/render 能读取并展示 TaskEvent 失败证据；
  - [ ] 证据构造失败降级且终态仍成功写入；真实 PostgreSQL/Worker/Console 集成测试通过。

#### FEAT-03: 既有修复代码复查

- **描述**: 对已存在的 `4096` 默认值/ConfigMap 改动、`7db95b2b` workspace 平台会话与 blocked/result_status 展示逻辑、租约续租/回收相关既有修复进行代码复查，记录发现并修复范围内缺陷。
- **验收标准**:
  - [ ] 逐项核对既有修复是否覆盖 P-02/P-03/P-05/P-08，列出结论与缺口；
  - [ ] 复查适配测试全部通过，发现的缺陷有修复与回归测试。

#### FEAT-04: Skill 失败信封与配置收口

- **描述**: 确认 `wecom-poc-push` v1.0.0 不再生效或升级到规范版本；补齐 82ba 对应助手推送配置；增加失败信封契约回归。
- **验收标准**:
  - [ ] 非零退出 Skill 必须输出单行 JSON 失败信封的回归覆盖存在；
  - [ ] 82ba 配置项修复后重跑不再返回 `NOT_CONFIGURED`，9fef 旧版本已退役；
  - [ ] 不放松平台对缺失信封的 `SKILL_OUTPUT_CONTRACT_VIOLATION` 判定。

#### FEAT-05: 生产版本对齐与发布验收

- **描述**: 生产迁移版本当前为 `0067`；在维护窗口内按“通告 → 停新请求、定时任务领取、任务领取及旧投递执行并排空在途 → 备份并盘点旧定时任务/未完成交付 → 停用不兼容历史定时任务（保留历史执行记录，升级后按新版本重建）→ 执行 `0068→0069→0070` 迁移 → 使用既有 `scripts/delivery_cutover.py --dsn <DSN> --tenant <TENANT>` 对完整租户清单做同范围只读盘点、检查 JSON 报告 `ambiguous` 并在为空时按规则接管明确未发交付（`--apply` 后只读复核，有发送风险项人工核实、不重发历史已发）→ 统一部署最新 `agent-runtime`/`agent-worker`/`agent-console-platform` 并在真实定时调度与外部投递暂停/隔离的前提下完成冒烟（无法独立隔离时把“启动真实投递服务之前”设为回滚判定点；通过前不开放生产写入）→ 恢复调度/投递/流量，用户通过 `/new` 创建新会话”直接升级到最新版本；不做旧定时任务兼容改造、不双写、不维护两套调度机制；`0070` 为不可逆结构调整，回滚依赖数据库备份恢复，回滚判定点在真实外部写入/发送之前；一旦发生真实外部发送，回滚必须对账/去重，不能仅靠数据库恢复。
- **验收标准**:
  - [ ] 维护窗口公告、停写/排空、数据库备份、旧定时任务盘点与停用、回滚判定点均有记录；
  - [ ] 迁移链从 `0067` 顺利到 `0070`，历史执行/审计/产物仍可查；旧定时任务不再领取/触发；
  - [ ] 交付 cutover：`scripts/delivery_cutover.py` 使用 `--dsn` 与重复 `--tenant` 覆盖完整生产租户清单，预检与 `--apply` 租户范围一致；只读退出码不代替检查 JSON `ambiguous` 字段，`ambiguous` 为空才 `--apply`，apply 后只读复核；明确未发按既有规则接管，不确定行人工核实，已发生外部发送事实不丢弃、无重复外发；归档报告不含 DSN/凭据；
  - [ ] 隔离冒烟期间真实定时调度与外部投递保持暂停/隔离、无真实外部副作用（或记录启动真实投递服务前的回滚判定点）；未以启动真实投递/定时触发作为冒烟验证手段；
  - [ ] 线上镜像版本包含 `7db95b2b` 与本需求修复，`runtime`/`worker`/`console-platform` 版本一致；
  - [ ] 节点 `ps -L -U 10001 -o stat= | grep '^Z'` 为 0，总线程数稳定；
  - [ ] 定时 Agentic workspace 可获取 `session-manager`/登录态，`blocked` 业务结果可见；
  - [ ] 未引入旧版本兼容层、双写或第二套调度机制；迁移/冒烟通过前不开放写入，回滚方案为数据库备份恢复（开放写入后恢复须评估新数据丢失）；真实外部发送发生后回滚必须包含对账记录。

#### FEAT-06: DB 瞬时故障下的快速恢复与执行资源保护

- **描述**: 采用方案 C（有限快速恢复）：只对成功/失败终态写入允许剩余预算内最多一次快速重试，对心跳续租的瞬时连接故障允许短暂快速恢复；重试次数与总时间严格有界（首次尝试 + 唯一重试 + 连接池等待 + 数据库执行 + 锁等待 + 必要取消清理），独立于心跳续租/租约窗口，不等待数据库恢复至租约过期；恢复失败快速退出、取消执行/心跳并释放本地执行槽，由既有 Reaper 兜底 `RUN_ABANDONED` 并释放 PG 准入额度。**本地执行槽（进程内）与 PG 准入额度（Run/run_admission_counter）是独立资源**：本需求只保证快速释放本地槽/连接/上下文；未成功提交终态的 Run 的 PG 准入额度由 Reaper 恰一次释放，有可用额度用户的新请求不因旧 Run 重试占槽等待，但达开放上限的同一用户/租户在 Reaper 前仍可能返回 `RUN_CAPACITY_EXCEEDED`；若业务要求连满额用户/租户也立即恢复，方案 C 无法提供，需重新定义机制与成本。心跳必须覆盖领取后完整准备（含 continuation 准备）与执行；每个 execution epoch 最多一个终态意图（正常挂起/主动交还/失权允许零个），首次尝试与唯一快速重试共享总预算；正常完成或正常挂起（WAITING_TOOL/WAITING_INPUT）先提交并清除 lease 后并发心跳返回未续租必须按已完成/主动交还处理（不取消完成协程、不重分类为失败、不额外结算、不新增 PG 查询）；失权/心跳恢复耗尽/取消停止执行且不得重新进入另一种终态结算；正常路径 SQL/Redis 调用次数与延迟门禁不劣于基线；不重放已执行业务操作，不对模型/Skill/Workspace/外部 API/普通事件写入增加重试，不引入异步后台结算/新持久化状态/队列/后台任务/Redis Run 租约。用户正常执行优先于故障现场完整保留。
- **验收标准**:
  - [ ] 正常路径零新增 PG IO、零新增 Redis IO，并以正常路径 SQL/Redis 调用次数与延迟门禁验证（与改动前基线对比）；业务操作（模型/Skill/Workspace/外部 API）不因本需求增加重试/重放；
  - [ ] 成功/失败终态写入剩余预算允许时最多一次快速重试，并受固定总时间预算（含连接池等待/DB 执行/锁等待 + 首次尝试 + 必要取消清理）约束，不随心跳续租延长；资源饱和/预算不足直接放弃重试；验收记录实测预算上界；
  - [ ] 心跳续租瞬时连接故障仅短暂快速恢复、次数/时间有界，不产生重试风暴；DB 持续不可用时快速停止，停止新增外部操作并回收当前执行，不等到租约过期；
  - [ ] 心跳覆盖完整准备阶段；确定失权/心跳耗尽停止执行并确认本地执行结束后释放槽，不调用 `_finalize_failed`、不写终态；正常完成/业务失败/正常挂起（WAITING_TOOL/WAITING_INPUT）/失权/心跳耗尽/取消各有明确处理；
  - [ ] 正常完成或正常挂起先提交并清除 lease（或已进入 WAITING）而并发心跳返回未续租时，必须按主动交还/已完成处理：不得取消正在完成的协程、不得把已完成重新分类为失败、不得额外结算；正常挂起/主动交还/失权退出允许零个终态结算意图，且不新增 PG 查询或状态机；
  - [ ] 每个 execution epoch 最多一个终态意图（正常挂起/主动交还/失权允许零个）；业务成功但 COMPLETED 提交失败不得被外层重新分类为 FAILED 或再进入一次结算；首次与唯一重试共享总预算（首次尝试 + 唯一重试 + 连接池等待 + DB 执行 + 锁等待 + 必要取消清理均计入）；验收记录实测总预算上界；
  - [ ] 恢复失败及时释放本地执行槽/连接/上下文；DB 恢复后不同用户（有可用准入额度）可立即获取执行槽，验证新用户执行延迟与槽释放速度；同一用户达上限、租户达上限在 Reaper 释放 PG 准入额度前仍返回 `RUN_CAPACITY_EXCEEDED`，三场景均有验证与边界记录；
  - [ ] 终态重试幂等：不重复写事件/消息或重复释放 admission；失权/业务异常/取消/非瞬时错误不重试；
  - [ ] 不引入异步后台结算、新表/队列/后台任务/Redis Run 租约或准入计数；超租约仍由既有 Reaper 落 `RUN_ABANDONED`；
  - [ ] 正常路径（含正常完成、WAITING 挂起、心跳续租）SQL/Redis 调用次数与延迟不劣于基线，且 WAITING/已提交终态与心跳返回未续租的竞态回归通过。

#### FEAT-07: 终态收尾 SQL fencing、时钟一致性与精简

- **描述**: 修正 `_finalize_run`/`_finalize_failed` 的终态 SQL 条件、CAS 失败分支和时钟口径；修正 `renew_execution` 在等待 Run 行锁期间跨越租约/绝对期限后错误续租的缺陷（取得行锁后以 PG 实际时间重判，单次数据库往返，不全局替换时间函数）；在不破坏 Conversation→Run→Continuation 锁序与事务原子性的前提下减少重复锁/重复终态流程/过宽查询。
- **验收标准**:
  - [ ] 终态 UPDATE 含 `tenant_id`、`is_deleted=false`、`status='RUNNING'`、`lease_owner`、`execution_epoch`、`lease_until > PG 当前时间`；租约过期或 owner/epoch 不符时绝不写终态；
  - [ ] `renew_execution` 在真实行锁等待跨过租约或 absolute deadline 后返回未续租且不修改租约/心跳行，保持单次数据库往返；真实 PG 回归覆盖；
  - [ ] 终态相关 `end_time/update_time/admission_released_at`/submission/operation 时间统一使用同一 PG 时钟口径；
  - [ ] CAS 落败后仍为 RUNNING 的行不会被 `_terminal_event` 合成成功/终态事件；
  - [ ] 终态与 claim 路径减少重复 `FOR UPDATE`、终态公共逻辑收拢，回归查询计数/锁行为不退化。

## 5. 非功能需求

| 指标ID | 类型 | 要求 |
|---|---|---|
| NFR-REL-01 | 可靠性 | 沙箱正常路径不增加额外 IO；僵尸泄漏修复后节点 UID 线程数不再随执行次数增长 |
| NFR-SEC-01 | 安全 | 失败证据脱敏，不包含 Cookie/Token/私钥/完整平台报文；保留既有安全边界 |
| NFR-OBS-01 | 可观测性 | 失败任务可从 Task 记录/导出直接定位 stderr 摘要、错误码、失败层与退出码 |
| NFR-REL-02 | 可靠性 | DB 短暂故障时仅允许有界快速恢复（终态最多一次重试、心跳短暂快速恢复），严格限制次数与总时间（覆盖首次尝试 + 唯一重试 + 连接池等待 + DB 执行 + 锁等待 + 必要取消清理，验收记录实测上界）；恢复失败及时释放执行槽并交回 Reaper，保证正常用户新执行延迟不被故障 Run 长时间占用；所有终态写入保持 lease/owner/epoch 栅栏与幂等；正常挂起/已提交终态与心跳未续租的竞态按主动交还处理，不重分类、不额外结算 |
| NFR-PERF-01 | 性能 | 正常路径（非 DB 故障）不新增 PG/Redis IO 或延迟：正常完成/WAITING 挂起/心跳续租的 SQL/Redis 调用次数与实测延迟不得劣于改动前基线，纳入回归门禁 |

## 6. 范围与边界

| 类别 | 内容 |
|---|---|
| **范围（In Scope）** | `packages/agent-core` bwrap/runner；`apps/agent-runtime` Run lease/终态收尾与 SQL fencing/时钟；`apps/agent-worker` task failure evidence/event/lease review；Console export/diagnosis review；Skill 失败信封回归；生产维护窗口升级 0067→0070 与发布验证 |
| **非范围（Out of Scope）** | 不引入新服务/新持久化表/补偿队列/异步后台结算；不引入旧定时任务兼容层/双写/双调度；不修改既有安全边界以容忍无信封 Skill；不把 `wecom-poc-push` 业务配置写进仓库密钥；不自动重放 `TASK_RESULT_UNVERIFIED`；不在模型/Skill/Workspace/外部 API/普通事件写入上增加通用重试 |
| **前置假设** | 生产发布需获得部署权限；`wecom-poc-push` Skill 制品可单独升级/退役；存量僵尸可通过滚动重启 runtime/worker 清理 |

## 7. 依赖与风险

| 风险ID | 描述 | 影响 | 缓解方案 |
|---|---|---|---|
| RISK-01 | `b353a13e` 的 worker 失联日志已不可得，无法事后定位具体 Pod 崩溃原因 | 只能通过代码复查与新增可观测性降低复发黑盒 | TASK-003 复查租约/心跳/回收链路；TASK-002 补齐崩溃回收事件与失败证据 |
| RISK-02 | 只发布代码不滚动重启旧 Pod，存量僵尸不会消失 | 节点仍可能立即耗尽 | TASK-005 明确滚动重启与节点验证 |
| RISK-03 | 生产从 0067 直接升级到 0070（经 0068/0069）跨多个版本且含不可逆结构调整 | 迁移失败/发布回归 | TASK-005 维护窗口停写排空、完整备份、旧定时任务盘点停用、迁移预检与备份恢复方案；发布后核对迁移 head/镜像 digest/历史可查 |
| RISK-06 | 故障期间终态恢复占用执行槽影响正常用户，或误把本地槽释放等同于 PG 准入释放 | DB 恢复后新请求排队或满额用户继续 `RUN_CAPACITY_EXCEEDED` | TASK-006 有限快速恢复：终态最多一次快速重试 + 心跳短暂快速恢复，失败立即释放本地槽；区分本地槽与 PG 准入额度（后者由 Reaper 释放），验证不同用户/同一用户达上限/租户达上限三场景 |
| RISK-04 | Skill 旧版本/推送配置缺失非平台代码缺陷 | 修复需运营配合 | TASK-004 明确制品/配置验收步骤 |
