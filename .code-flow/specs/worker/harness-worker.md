---
{
  "description": "任务、调度与投递",
  "next_rule": 17
}
---

# harness-worker

## Rules

- [RULE-worker-001] PostgreSQL 是 Schedule、Fire、Task Execution 与 lease 的唯一权威，Redis 仅作独立 wake-up/cancel hint。任务执行类型与等待状态由共享 contracts 持有，Reminder、Skill、Agentic 与内部 Batch 使用同一执行权模型；等待释放执行 lease，恢复同一 Execution 不消耗业务重试。Scheduler 在锁外准入、锁内复检，原子写唯一 occurrence Fire、冻结 Execution 与调度进度，Fire 不持有第二套 claim/lease。Worker 使用数据库 claim 与 owner/epoch/有效 lease CAS，按 Schedule 策略原子控制根执行并发及顺序；全局遵守 operation→Schedule→Fire→任务树→事件/发件锁序。claim 与收尾均执行绝对 deadline，过期任务不得执行或提交成功；取消、回收、等待续接及终态共享原子状态/事件边界。 模型调用实时控制例外：Run/Task 执行权、PG lease、准入与业务状态仍以 PostgreSQL 为唯一权威；模型选择/dispatch/容量窗口/实时租约可由同租户 Redis Lua 原子承载，所有 key 显式 KEYS 且同 slot，reserve 在 PG 配置行共享锁内复核并提交精简证据后才发上游，renew 零 PG IO，settle 先 PG 条件校验/提交终态证据再 Redis SETTLE（Redis 使用已提交 outcome/usage）；Redis 控制态丢失时 READ COMMITTED 恢复栅栏以两个 PG 读取集合重建，缺失 PG 证据的过期预占经恢复栅栏确认未提交后排除；Task 事件/checkpoint 按模型/工具/终态边界成组且不更新 last_checkpoint_id；HPA 指标保持每 Pod 发布。

- [RULE-001] 异步工具调用以租户、owner 与真实工具调用身份唯一，输入指纹用于同身份冲突判断，不能参与唯一身份以放行变参重试。提交与结果必须可持久重放；等待前检查结果就绪，按每个调用保存独立 receipt 与消费水位，结果乱序或重复不得丢失或重复消费。持久收件箱与数据库补扫保证恢复正确性，独立唤醒 hint 仅降低延迟；终态收到迟到结果不得恢复执行，但可幂等物化为会话事实（`BACKGROUND_RESULT`）供下一轮读取；物化失败、会话已删除或跳过必须显式可观测。

- [RULE-002] 人工交互是 Execution 所属的持久待处理状态；问题、检查点、进入等待与释放执行权必须原子提交，问题有效期不得超出执行 deadline。回答须同时核对交互 OPEN、执行确在等待、取消标记与有效期，再原子保存回答并排队续接；相同回答幂等，变化冲突。仅停止未来调度时保留已开始执行与 OPEN 问题，终止全部或超时时才原子关闭；任何回答或迟到结果都不得复活终态。

- [RULE-003] 投递意图与业务执行状态分离：PUSH 的最终结果及人工问题先持久化独立投递记录，再以稳定业务键、持久尝试和有效发送租约驱动；只有接收方明确证明送达才能确认成功，失败不得改写业务执行终态。NONE 的定时结果与问题只由任务中心读取，禁止产生投递、会话消息或通知未读。即时正文采用创建时的明确目标，允许扇出的即时产物按业务授权冻结逐目标意图，路由失效不得猜测其他会话，跨租户扫描和崩溃恢复必须有界且可前进。Schedule 的 PUSH 目标是 Schedule 的显式配置，独立于创建入口；没有有效目标时为 NONE，任务中心 pull 始终可用。Worker 持久化外发意图，Runtime 持有外发尝试与回执，站内入箱单独确认。仅确定未发且可恢复才自动重试外发。受理重放沿用原身份，不能据此确认送达。

- [RULE-004] 扇出前必须在父任务行锁内同时确认 `status=RUNNING`、`cancel_requested=false`、`lease_until > now`、`lease_owner` 与本执行一致；已取消或已失约的父任务不得创建可执行 Child（`_require_live_owner`）。

- [RULE-005] fan-in 只对 BATCH 父执行生效；BATCH 父执行写终态后必须继续调用 `settle_child` 向上聚合，直到根或非 BATCH；请求取消的父任务必须由取消路径收尾为 `CANCELLED`，不得被扇入改写成成功或失败；Agentic ASYNC Skill 子 Task 不是 BATCH 子任务，父 Execution 必须继续等待 operation 结果。

- [RULE-006] 每次 Fire 必须用当前 Skill artifact 的 invocation_contract 重新校验渲染后的参数；契约缺失、参数不兼容或工具通配必须作为永久 admission 失败处理，不得创建 Execution，CRON 进入 NEEDS_ATTENTION、ONCE 进入 ENDED。

- [RULE-007] Worker 按共享结果契约完成结算并持久化原始退出事实、执行判定、业务结论及可访问结果引用。后台回执传递已验证事实。报告和业务数据不能作为等待、扇出或投递指令，投递状态不改写已经确定的执行或业务结论。

- [RULE-008] Agentic 恢复必须按 assistant 声明逐个 call 对账，覆盖 declared-only、prepared-partial、prepared-only、operation pending/without-child、denied-before-prepared、sync-unknown；不得把声明窗口当首次执行，不得从原始 assistant 参数重放。

- [RULE-009] Worker 的 execute(target=skill) 必须通过 SkillExecutionRouter 映射 SnapshotSkill.key + tool → 冻结 allowlist/schema/retry_safety；只有说明的 Skill 返回 SKILL_NOT_EXECUTABLE；结果映射 typed ToolResult，ASYNC 子 Task 冻结所选工具 retry_safety。

- [RULE-010] 聊天触发的 ASYNC SKILL 只在运行中异常决策时保留 Human 交互；参数问题必须在触发前由 invocation_contract preflight 拦截。任务详情向聊天暴露最小 pending_human（interaction_id、question、input_schema、deadline_at）；聊天回答通过 answer_task 复用既有 respond CAS/幂等，恢复同一个 Execution，不新建 Task。IM 入口不得投递完整后台问题，只保留任务中心或短提醒。

- [RULE-011] Draft 的确认/拒绝是用户动作，只能由真实用户消息的确认来源驱动（`confirmation_surface` + `ref=用户消息 id`），模型或同轮创建不能自确认；只处理会话内最近一条、且属于上一轮 Run 的已展示预览，不回退到更早 Draft。出站入口须能证明最新预览在用户动作到达前已送达同一目标，且其他预览没有歧义地抢占最后展示位置。✅ 回执早于动作、较早预览的送达早于最新预览的发送。❌ 用执行期间才写入的回执授权旧消息，把等待回执超时当成发送结束，或在乱序/顺序不明时回退。拒绝立即把 `PENDING` Draft 置 `REJECTED`，不创建/修改 Schedule；同一确认来源重放返回首次结果。拒绝后再“确认”时没有待确认 Draft，必须重新生成预览并再次请求确认。

- [RULE-012] 投递 attempts 只由真实发送失败消耗；平台设置不可用不消耗并单独计量；耗尽的 PENDING 必须结算为 FAILED；投递循环按单条推进心跳，监督器不得把慢批次当停摆。

- [RULE-013] Worker 释放本地执行槽后应唤醒既有任务领取入口。唤醒信号只负责调度，领取仍以持久状态、服务端时钟与租约为准。

- [RULE-014] 队列深度观测复用领取资格的业务谓词，并与任务领取的事务和故障路径独立。采样失败不发布失真的队列值。

- [RULE-015] Worker 的 Skill 任务重试裁决先看识别到的未启动事实：父进程 spawn 失败，或 bwrap 在创建/派生命令前失败（按 stderr 前缀识别）时，即使冻结 retry_safety 为 NON_RETRYABLE 也按可重试失败计入任务重试预算；进入命令后的失败仍按冻结安全性分流，除已知 bwrap 启动前缀外不得用普通 stderr 推断未启动。

- [RULE-016] 更新定时任务时，省略投递设置须继承基准修订的投递意图与目标。显式关闭推送优先于入口默认策略。目标变化须可核对并重新确认。✅ 跨入口只改时间仍保留原目标或不推送。❌ 因当前入口或最近绑定变化自动改投。

## Conventions

- **结算与回执保留验证结果**（RULE-007）：✅ 结构化审查发现保留原始退出事实并按已完成结算；❌ 把报告当成等待或扇出指令，或用投递失败改写业务结论。

- **Run 来源的新 operation 冻结单次执行预算**：`TaskService._creation_values` 对有 `runtime_operation` 的 Task 使用 max_attempts=1，Child 继承；JOIN 从冻结 execution snapshot budget 读取带时区 run_deadline_at，并与自己的 Task deadline 取较早值，DETACH 受理后使用独立 Task deadline。立即提交每个真实 call 独立 operation，传输重试使用 `runtime-op:{operation_id}:submit/cancel`；受理响应包含可信 run/actor/operation/call/hash 与真实首次 Task 状态。✅ 重投同 operation，结果先到也不回退状态；❌ 把同 Run、Skill、输入的两次明确调用合并，或把提交未确认伪称 Task FAILED。

- **Parent-Child 批量幂等**：Parent 在**单事务**内创建 Child（带 `root_id`/`parent_id`/`item_key`），Child 幂等键为 `parent:{parent_id}:{item_key}`；partial unique `(parent_id, item_key) WHERE parent_id IS NOT NULL AND is_deleted = false` 保证同一 Child 只创建一次。reclaim 后已有 Child 只等待 fan-in，**不重复 fan-out**。（`application/batch_fanout.py`、`batch_fanin.py`）**`item_key` 只由严格 JSON 派生**（`muad_contracts.canonical`，2026-10-07）：显式 `item_key` 优先，否则规范化 JSON 的 sha256 前缀。❌ 用 `default=str` 兜底——`date(2026,1,1)` 与 `"2026-01-01"` 会撞成同一个键，partial unique 把第二条 Child **静默合并掉**（少跑一条且不报错）；键算不出来一律 `BATCH_PLAN_INVALID`（确定性失败）。
- **来源 operation 与父子事务使用同一锁序**：`application/terminal_tasks.py::lock_task_tree` 先锁可信 `runtime_operation`，再锁 root/Parent，最后更新 Child；无 operation 的既有任务沿用 Parent→Child。取消、终态、fan-in、deadline 和 reclaim 均遵守；扫描有界，每个根任务树独立提交，不跨无关 operation 保留行锁。✅ operation→root→Parent→Child→TaskEvent/outbox；❌ 先 UPDATE Child，或拿 root 锁后反向拿 operation 锁。
- **扇出前必须证明「本次执行仍持有父任务」**：父行锁内四格一起看——`status=RUNNING`、`cancel_requested=false`、`lease_until > now`、`lease_owner` 与本执行一致；已取消/已失约的父任务**不得**建出可执行的 Child（`application/batch_fanout.py` 的 `_require_live_owner`）。✅ `_require_live_owner(locked, claimed, moment)`；❌ 只按 `id` 加锁就插 Child。
- **fan-in 只对 BATCH 父执行生效**：`reclaim` 会把崩溃的父任务置回 `QUEUED`，此时最后一个 Child 终态若不肯聚合，父任务再没有下一个事件可触发 fan-in，只能停到 deadline；已请求取消的父任务除外（那要由它自己的取消路径收尾成 `CANCELLED`，不能被扇入改写成成功/失败）（`application/batch_fanin.py`）。Agentic 的 ASYNC Skill 子 Task 不是 BATCH 子任务，父 Execution 必须继续等待 operation 结果，不能被聚合为终态。
- **JOIN 根终态只经一个原子边界发布**：`application/terminal_tasks.py::write_terminal` 在调用方事务中完成状态/租约 CAS、TaskEvent 和 `runtime_result_outbox`；先 flush 事件满足复合 FK，再写发件，仍由同一事务提交/回滚。成功、失败、取消、deadline、崩溃耗尽及 BATCH fan-in 共用；BATCH Child 不发根结果，Task-owned ASYNC Skill 子 Task 终态经 `runtime_result_outbox` 发 `TaskToolOperationOwner` 到父 Execution 的操作收件箱（不是根结果）；DETACH 保留现有 final delivery。event_id 由 tenant/task/终态 seq 稳定派生。✅ 三者同事务，回滚三者都不存在；❌ 提交终态后再另起事务补结果发件。
- **Task-owned ASYNC Skill 子 Task 是持久执行载体**：提交 operation 后创建真实 Skill 子 Task（`parent_id=Agentic Execution`、`source_operation_id=operation_id`、`completion_mode=JOIN`、稳定幂等键），由正常 claim/lease 执行；子 Task 终态经 `runtime_result_outbox` 回写 Task owner 操作收件箱；父 Execution 保持 `WAITING_EXTERNAL`，由补扫续接。✅ 崩溃后子 Task 可重领、operation 不重复创建；❌ 只写 operation 不执行、直接跨 schema 写 `runtime.*`、或把父 Execution 当 BATCH 聚合。
- **取消的状态判断与写入必须在同一 Task 行锁内**：`TaskService.cancel` 按上述锁序取锁后 refresh；`QUEUED/WAITING` 通过共享终态函数写 CANCELLED、取消标记、事件与结果发件，`RUNNING` 保留状态并持久化 cancel_requested，由 Worker 协作停止。✅ 锁内复检再写取消意图，claim 赢了也留下 RUNNING/true；❌ 无锁读 QUEUED 后挑 CAS 分支，claim 抢跑导致两条 CAS 都不匹配并丢掉取消。
- **结果确认必须有 durable 证据**：`results/dispatcher.py` 发送前在 PG 预留 attempts/lease 并提交，网络在事务外；只有同 event_id 且 persisted=true 才写 SENT，旧租约不能确认。超时/5xx/非法回执退避，确定性 4xx 或耗尽保留 FAILED 并告警；有界前进游标保证其他租户能被扫描。启动参数从 SharedSettings 注入，具体默认值以设置定义为准。✅ durable duplicate 同样确认；❌ 仅凭 HTTP 2xx 或 Redis hint 清掉发件。
- **取消可以先于 Task 到达**：可信来源在同 operation 行锁内写 cancellation tombstone，submission_hash 可为空；后续提交复核 tenant/run/call/actor 和指纹，已取消则 TASK_OPERATION_CANCELLED，不建 Task。FAILED 结果发件通过内部 admin retry 入口恢复，保持原 event_id/payload，并在 TaskEvent 留下操作者与原因。✅ 同来源取消重放、保留原结果重投；❌ 跳过 tombstone 创建 Task，或为修复投递重建业务任务。
> **任务投递按目标记账**（RULE-003）：结果按执行、问题按交互绑定稳定身份。Worker 记录外部交接，Runtime 记录外发尝试与结局。本地流目标按持久入箱回执确认。✅ 整条确定未发且可恢复才退避重试，耗尽及时结算。❌ 把 APPLIED 当送达、以 task_delivery 作为唯一外发事实、解析失败重发或用外发覆盖站内入箱。
- **投递队列跨租户，必须公平且互不连坐**：按 `(最早待投递记录的 create_time, tenant_id)` 的**前进游标**逐租户取快照（`delivery/service.py` 的 `_query_pending_tenants`），单租户取快照失败只跳过它自己；预留（发送前自增 `delivery_attempts` 并提交）超过 `DELIVERY_RESERVATION_LEASE_SEC` 仍未回执的，按「那次尝试随进程没了」结算成 `FAILED`，不留永远无法再被领取的 `PENDING`（`delivery/service.py` 的预留结算路径）。✅ 固定前缀之外的租户每轮都会被看到；❌ 取「最早的前 N 个」且失败即抛——前 N 个选不出候选或读不到设置时，后面的租户永远轮不到。
- **回收同样受重试预算与退避约束**：`attempt >= max_attempts` 的崩溃任务终态 `FAILED(TASK_ATTEMPTS_EXHAUSTED)`，其余置回 `QUEUED` 并退避 `RETRY_BACKOFF_BASE_SEC * 2**(attempt-1)`（`worker/service.py` 的 reclaim 与退避路径）。
- **指标归属见 `harness-arch.md`**：回收指标归 Runtime，Worker 对应指标见各自 catalog；带 label 的计数器只进 `/metrics`，不写结构化 metric 日志。
- **指标是双出口，且仍有两枚计数器未进 `CATALOG`**：Worker 的计数既写结构化 `metric` 日志（`metric/amount/total`），也经 `inc_counter` 进 `/metrics`；无 label 的计数走 `increment()`，两出口同时写（`apps/agent-worker/src/muad_agent_worker/metrics.py`）。仍有个别计数器**不在 `CATALOG`**，因而无流量时不会出现在 `/metrics` 目录中（具体清单以 `metrics.py` 为准）。✅ 无 label 计数用 `increment()`（如需零流量可见须先登记进 `CATALOG`）；❌ 假设所有计数器都能在 `/metrics` 里凭空看到。
- **claim 不止 Task**：Delivery 与 Scheduler 各自持有 `FOR UPDATE SKIP LOCKED` 的取候选路径（`delivery/service.py`、`scheduler/service.py`），Scheduler 在事务内还会按 `revision`/`next_fire_at` 复检一次 CAS，暂停/删除若已赢得竞态则不返回行。投递退避为 `delivery_backoff_base_sec`（设置项，默认值以设置定义为准）× `2**delivery_attempts`，且 `delivery_attempts` 在发起请求前自增并提交，崩溃重启不丢退避进度（`delivery/service.py`）。
- **租约守卫式 CAS**：写任务状态的条件必须同时含 `lease_owner = 本实例` 与 `lease_until > now`——租约失效即失约，避免卡住后恢复的 Worker 用过期结果覆盖别人的执行（`worker/service.py` 的终态 CAS）；Schedule 侧口径为「状态判断与写入在同一行锁内完成」（`scheduler/service.py`）。**续租同口径**（`worker/service.py` 的心跳路径）：只认**当前租约仍有效**，否则卡顿超过租期后一次心跳就能把失效的执行权续到未来。✅ 续租条件含 `lease_until > now`；❌ 只看 `status`/`lease_owner` 就续租。
- **执行与租约维护共同受监督**：`run_once` 等的是「执行结束」与「心跳退出」中的先者，心跳先退出（续租连续失败或失约）即叫停本地执行（`worker/service.py` 的 `_supervise_task`）。续租的瞬时 DB 错误有界重试，重试用尽就退出心跳；**绝不**让执行器脱离租约监控——终态 CAS 拦得住写库，拦不住已经发生的外部副作用。
- **Skill 结果按协议强校验**：`result` / `wait` / `wait.external_ref` / `wait.not_before` 形状不对即 `TaskExecutionError(SKILL_RESULT_INVALID)`（**确定性**失败，不消耗重试预算），并且解析本身处在 `run_once` 的统一异常处理内——否则类型错会冒泡出去，任务停在没有心跳的 `RUNNING` 等回收、然后重跑同一个确定性错误（`worker/execution_outcomes.py`）。
- **deadline sweep 有独立循环**：Scheduler 的到期触发与 deadline sweep 是两个互相独立的受监督循环（`scheduler/service.py` 的 `asyncio.gather(fire_forever, sweep_forever)`），一轮慢的 Schedule 解析不得把 sweep 推后整轮——`task_deadline_sweep_interval_sec` 必须是实际最大延迟。✅ `asyncio.gather(fire_forever, sweep_forever)`；❌ 串在同一个 `while` 里先 `await run_due()` 再 sweep。

## Avoid

- 违反上述任一规则的实现必须修复；与此 Spec 冲突的文档以本 Spec 与 `docs/` V1.4 为准。

## Applied Deltas

- {"source":"2026-11-15/scheduled-task-v2/scheduled-task-v2.md#TASK-007#DELTA-001","op":"add","rule":"RULE-001","payload_sha256":"50c8f5cd4fb9ebaa495fc0e4e9447c3bfb9a0f604cc82d1e083026ea99d1e117","at":"2026-11-16T05:09:15.751Z"}

- {"source":"2026-11-15/scheduled-task-v2/scheduled-task-v2.md#TASK-019#DELTA-001","op":"update","rule":"RULE-worker-001","payload_sha256":"574a4f4af9aa84a23f9c261e9611835466ed2fea6c4cd9ad30de19351bc87cc3","at":"2026-11-16T05:09:15.751Z"}

- {"source":"2026-11-15/scheduled-task-v2/scheduled-task-v2.md#TASK-021#DELTA-001","op":"add","rule":"RULE-002","payload_sha256":"1973d218b1f6dae1aca038d4aba9d809cef8c8a475dabd19bb4d7a8634e51cff","at":"2026-11-16T05:09:15.751Z"}

- {"source":"2026-11-15/scheduled-task-v2/scheduled-task-v2.md#TASK-022#DELTA-001","op":"add","rule":"RULE-003","payload_sha256":"479c01d3baf5396ab24664d74c31cd4bcb9aed1f2182d97904bfe96bde47c4ff","at":"2026-11-16T05:09:15.751Z"}

- {"source":"2026-11-17/async-skill-background/async-skill-background.md#TASK-003#DELTA-001","op":"update","rule":"RULE-001","payload_sha256":"9a4de02fbd835c4d954fb307e1f1cef91f51f6ef0daafe2197fe65416aadd154","at":"2026-11-18T11:48:11.022Z"}

- {"source":"2026-11-18/spec-rule-promotion/spec-rule-promotion.md#TASK-001#DELTA-009","op":"add","rule":"RULE-004","payload_sha256":"236a93a832a41276e8cdba358a5b28fcc07163604e5814334681a37138a5c671","at":"2026-11-18T14:06:44.262Z"}

- {"source":"2026-11-18/spec-rule-promotion/spec-rule-promotion.md#TASK-001#DELTA-010","op":"add","rule":"RULE-005","payload_sha256":"5cb69af33b6568e148ffea44c7b095941e5888c8b7b0d3def0948b29cb58c2eb","at":"2026-11-18T14:06:44.262Z"}

- {"source":"2026-11-18/execution-and-delivery/execution-and-delivery.md#TASK-005#DELTA-001","op":"update","rule":"RULE-003","payload_sha256":"8b70684ff985a3fef4b4c70bee41c50bf0fa9fd47dd2478951db0e0631b62ff4","at":"2026-11-19T14:00:41.766Z"}

- {"source":"2026-11-20/scheduled-skill-invocation/scheduled-skill-invocation.md#TASK-005#DELTA-005","op":"add","rule":"RULE-006","payload_sha256":"bab36447c2a8a66f430bbb55e0d2395800f7c023762b2015a9e5df3e28bda669","at":"2026-11-20T13:18:06.407Z"}

- {"source":"2026-11-24/skill-results-conversation-finalization/skill-results-conversation-finalization.md#TASK-003#DELTA-001","op":"add","rule":"RULE-007","payload_sha256":"a26c8d21cc1ffb7b64ac0d453fce8a3b8807c761affaebb32d67939861dbc703","at":"2026-11-24T09:27:16.305Z"}

- {"source":"2026-11-21/agent-execution-contracts/agent-execution-contracts.md#TASK-003#DELTA-001","op":"add","rule":"RULE-008","payload_sha256":"d002637124e6bffb2884fd217bffc012b75eb0ab0dc80efd2c9ffc96038deae4","at":"2026-11-28T01:04:28.947Z"}

- {"source":"2026-11-21/agent-execution-contracts/agent-execution-contracts.md#TASK-009#DELTA-001","op":"add","rule":"RULE-009","payload_sha256":"a54acfe70f961e725c837ba8cbcce57e783930efbba7866959de80c9e47d6182","at":"2026-11-28T01:04:28.948Z"}

- {"source":"2026-12-03/wecom-run-human-input/wecom-run-human-input.md#TASK-006#DELTA-001","op":"add","rule":"RULE-010","payload_sha256":"07a303825b3c55adbc8b26b2f184e300fd6d3f12013162e5e53fc02acf72c444","at":"2026-12-05T13:09:14.716Z"}

- {"source":"2026-12-05/human-input-text-unification/human-input-text-unification.md#TASK-004#DELTA-001","op":"add","rule":"RULE-011","payload_sha256":"2da8229a8ec737da1741ce83c298a90374430bf25925fe25bd122a3a656f39f4","at":"2026-12-06T05:54:12.483Z"}

- {"source":"2026-12-06/audit-remediation/audit-remediation.md#TASK-007#DELTA-001","op":"add","rule":"RULE-012","payload_sha256":"9b9d5a894e167c7f0f56b650cdc31eef9945a29c13c2a4da9558293252bb2142","at":"2026-12-09T15:44:42.147Z"}

- {"source":"2026-12-06/audit-remediation/audit-remediation.md#TASK-009#DELTA-001","op":"update","rule":"RULE-005","payload_sha256":"77f8de998a27ec4a9d69d2c32c9584d2de1b65cba6d9f585c814bbe78b929caf","at":"2026-12-09T15:44:42.147Z"}

- {"source":"2026-12-06/audit-remediation/audit-remediation.md#TASK-016#DELTA-001","op":"add","rule":"RULE-013","payload_sha256":"1517c4d706adc09bea124146f6ef0a582df56cd281dc80a5132527f36ab22035","at":"2026-12-09T15:44:42.148Z"}

- {"source":"2026-12-06/audit-remediation/audit-remediation.md#TASK-017#DELTA-001","op":"add","rule":"RULE-014","payload_sha256":"d8909e793fa85c159c5a9974877b19442f4878a839301b14b41a6f41c3d7c3b3","at":"2026-12-09T15:44:42.149Z"}

- {"source":"2026-12-06/audit-remediation/audit-remediation.md#TASK-019#DELTA-002","op":"add","rule":"RULE-015","payload_sha256":"3882f49099aaf1d238a0b6bb2054c8e42570df9d3328599ce0cb9ce604a62275","at":"2026-12-09T15:44:42.149Z"}

- {"source":"2026-12-12/schedule-draft-preview-ux/schedule-draft-preview-ux.md#TASK-004#DELTA-001","op":"add","rule":"RULE-016","payload_sha256":"e0704ce470b3e9aa541b70a85ad8da2b9fd52c98bf08cae544447f755af80e3b","at":"2026-12-13T07:44:26.027Z"}

- {"source":"2026-12-13/unified-message-delivery-completion/unified-message-delivery-completion.md#TASK-008#DELTA-001","op":"update","rule":"RULE-003","payload_sha256":"5d0b0fe90ca2cf15427c452974960cc3886e28e99d673066915bab8f2aecbae2","at":"2026-12-16T03:43:09.525Z"}

- {"source":"2026-12-16/runtime-pg-io-reduction/runtime-pg-io-reduction.md#TASK-008#DELTA-001","op":"update","rule":"RULE-worker-001","payload_sha256":"2811c3a6c2efe7687ca1419c380e30ef4a7ce7a08581942c765413f2bf4c60da","at":"2026-12-18T17:59:03.849Z"}
