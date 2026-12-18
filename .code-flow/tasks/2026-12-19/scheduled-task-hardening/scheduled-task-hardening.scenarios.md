# 定时任务健壮性修复 · 人工验收场景

关联：[PRD](scheduled-task-hardening.prd.md) · [后端设计](scheduled-task-hardening.backend.design.md)

除特别说明外，场景在隔离环境或批准的 staging/维护窗口执行；不连接生产数据与真实外部平台。故障注入由测试负责人在隔离环境调度并在结束后恢复。缺少真实多副本/模型探针/Redis 故障环境时，记录缺失项与 owner，不把本地结果冒充满意结论。

**通用前置**

- 使用真实 PostgreSQL、真实 Console Platform / Agent Runtime / Agent Worker（可起 2 个 Worker 进程或 2 个 Pod 模拟多副本）；模型/摘要模型可用可控测试模型或真实模型池（按场景选择）。
- 测试账号拥有创建 Draft/确认/查看任务中心权限；准备至少 2 个不同客户参数化 Skill（或等价的参数化定时 Skill）与一个可配置摘要模型的 Agent。
- 运维可查看 `task.task_schedule` / `schedule_fire` / `task_execution` / `task_schedule_draft`、Console 内部错误响应、Worker 指标与日志（只看非密钥诊断字段）。

---

## S-01 定时 AGENTIC：版本分叉后正常执行，摘要模型实际生效

**目标**：验证 FEAT-01/02：成员与凭据版本不一致不会误报 `MODEL_CREDENTIAL_CHANGED`；配置的摘要模型在定时 AGENTIC 触发上下文压缩时真的被调用。
**负责人**：定时任务验收人员 + 模型池验收人员。
**前提**：Agent 使用一个模型池（1 个成员），凭据初始 revision=1；通过编辑凭据或成员操作让 `model_deployment.revision` 与 `model_credential.revision` 不同（例如只更新一次凭据使凭据 revision+1）；Agent 的 `compaction.summary.model_ref` 指向另一个已启用且可解析的摘要模型（模型池成员/凭据完整）。准备可记录调用次数的测试模型/摘要模型探针。

1. 用该 Agent 创建并确认一个**周期 CRON**（例如每分钟 `* * * * *`）的 AGENTIC 定时任务，prompt 要求产生较长上下文/触发压缩（或有足够消息使摘要层被需要）；不得使用 ONCE 一次性任务，因为后续必须等待第二次自然触发。
2. 等待首次触发，查看 Fire/Execution 状态与任务结果。
3. 查看 Worker/模型探针日志与指标，确认主模型与摘要模型都被调用；确认任务未报 `MODEL_CREDENTIAL_CHANGED`。
4. 查看 Execution 的快照内容（非密钥）确认池成员冻结版本等于凭据 revision，摘要模型包含可解析的成员与参数定义。
5. **P0 业务回归（已有任务更新 Key/池权重）**：
   - 保留原定时任务，不删除/不重建；在 Console 修改该 Agent 使用的模型 Key（凭据 revision 递增）。
   - 等待原周期任务**下一次自然触发**（第二次触发，由周期 CRON 自然产生，不手工改指针），确认使用最新凭据版本执行成功、无需重建任务。
   - 修改模型池成员权重（不改变凭据版本关系），确认不发生错误的凭据版本冲突，后续触发成功。
   - 在快照冻结后、凭据解析前制造真实 Key 更新（见 E-01），确认仍保留真实版本冲突保护与安全释放。

**预期**：

- 首次 Fire 成功创建 Execution 并完成（或按脚本进入正常业务结果），无凭据版本不符失败。
- 摘要模型层被实际调用（探针记录摘要模型请求）；不是静默跳过摘要层。
- 快照中池成员版本与凭据版本一致；没有明文密钥出现在快照/日志。
- 已有任务更新 Key 后下一次自然触发使用最新凭据版本并成功；修改池成员权重不产生错误版本冲突；真实“冻结后、解析前更新 Key”的竞争仍按 E-01 正常保护。

---

## S-13 FEAT-01 独立发布：未配置摘要模型时更新 Key/权重与真实轮换保护

**目标**：验证 FEAT-01 可作为独立修复提交/发布并独立验收，不依赖摘要模型（FEAT-02）或后续调度/性能任务；同时覆盖成员凭据版本一致性与真实轮换保护。
**负责人**：定时任务验收人员。
**前提**：使用一个 **未配置 `compaction.summary.model_ref`** 的 AGENTIC Agent（或摘要模型留空）；模型池有 1 个成员，凭据初始 revision=1；先通过编辑凭据/成员使 `model_deployment.revision` 与 `model_credential.revision` 不同。准备可控制轮换时机的模型凭据测试入口。

1. 用该 Agent 创建并确认一个周期 CRON（例如每分钟 `* * * * *`）的 AGENTIC 定时任务，不删除/不重建。
2. 等待首次自然触发执行成功；核对 Execution 快照中池成员冻结版本等于凭据 revision（非部署成员版本），摘要模型为空且任务正常完成、未报 `MODEL_CREDENTIAL_CHANGED`。
3. 在 Console 更新该模型凭据 Key（凭据 revision 递增），等待原任务**下一次自然触发**，确认使用最新凭据版本成功。
4. 在 Console 修改模型池成员权重（不改凭据），等待下一次自然触发，确认没有误报凭据版本冲突且执行成功。
5. 制造真实轮换竞争（快照冻结后、凭据解析前更新 Key），确认返回 `MODEL_CREDENTIAL_CHANGED`、安全释放未发送预占且不产生半条执行；检查诊断字段仅含非密钥定位信息。
6. 检查日志、快照、错误摘要无 api_key/base_url 明文。

**预期**：

- 已存在任务无需重建即可在更新 Key 后的下一次自然触发使用最新凭据版本成功。
- 成员权重修改不产生错误版本冲突。
- 冻结后解析前的真实更新仍触发真实冲突保护与安全释放。
- 诊断字段含 deployment_id/credential_id/expected_revision/actual_revision（按存在），无密钥泄漏。
- 以上全部在无摘要模型配置下完成，证明 FEAT-01 独立可发布。

---

## S-02 定时 SKILL：模型禁用/无凭据仍可执行

**目标**：验证 FEAT-03：固定 Skill 定时不受模型 enabled/凭据影响。
**负责人**：定时任务验收人员。
**前提**：准备一个参数化 Skill（如值守日报导出，按客户参数输出结构化结果），Agent 已授权该 Skill；先正常创建并确认一个 SKILL_PLAN 定时任务（或先创建 Draft 后停用模型）。随后在 Console 禁用该 Agent 使用的模型，或移除/禁用该模型的所有执行凭据。

1. 在模型被禁用或模型无可用凭据的状态下，通过对话/接口创建或确认一个 SKILL_PLAN 定时任务（包括新建 Draft → 确认）。
2. 等待 Fire 触发并执行完成。
3. 检查任务中心结果、产物/推送与 Fire 状态。

**预期**：

- Draft 预检与确认成功；Fire 准入成功创建 Execution，不被 `MODEL_DISABLED`/`CREDENTIAL_MISSING` 拒绝。
- Skill 正常执行并产生预期结果；REMINDER 模式在同等条件下也正常；对照组 AGENTIC 定时任务仍按规则因模型不可用被拒绝/进入待处理状态（行为不变）。

---

## S-03 批量/并发确认与 Schedule 数量配额

**目标**：验证 FEAT-04：确认边界强制用户 Schedule 数量上限。
**负责人**：定时任务验收人员 + API 并发验收人员。
**前提**：平台设置 `schedule.max_schedules_per_user` 调小到可测试值（如 2，测试后恢复）；同一用户没有存量非终态 Schedule。

1. 连续创建 4 个不同的 CREATE Draft（都不确认，Draft 创建阶段均成功）。
2. 逐个确认前 2 个：均成功创建 ACTIVE Schedule。
3. 确认第 3/4 个：应被拒绝并提示配额超限（错误信息可读，不暴露内部细节）；查看 DB/列表确认非终态 Schedule 仍为 2 个、无半条 Schedule/Revision 残留、失败 Draft 仍为 PENDING 可拒绝或重试。
4. 另一个独立用户并发触发多个 CREATE Draft 的确认（测试阈值内/外），确认最终成功数不超过配额且失败方无残留。
5. 对一个已超配额状态下的目标 Schedule 发 UPDATE Draft 并确认：仍成功（不占新增名额）。

**预期**：配额只由平台设置决定；批量/并发均不能绕过；UPDATE 不受限；失败确认可重试且无脏数据。

---

## S-04 CRON 校验：5 段唯一口径

**目标**：验证 FEAT-05：所有入口只接受规范 5 段标准 CRON。
**负责人**：定时任务验收人员。
**前提**：可分别通过对话（模型 authoring 工具）与 Draft 接口提交配置；准备合法与非法表达式样本：`0 9 * * *`（合法）、`0 0 12 * * *`（6 段）、`@hourly`（别名）、`60 9 * * *`（非法分钟）、`0 9 * *`（4 段）、`0 9 * * * *`（6 段）、`0 9 31 2 *`（无合法触发日期）、`R * * * *`（随机扩展）、`0 9 L * *` / `0 9 * * 5#2`（非标准扩展）。

1. 分别通过两条入口用上述表达式创建 Draft。
2. 观察每条的结果与错误提示字段位置。
3. 对合法表达式确认并等待触发，核对该任务在配置时区的计划时刻（含 DST 日期）与 Fire 记录。

**预期**：

- 仅 `0 9 * * *` 接受；其余均被显式拒绝（包括 6 段/别名/非法范围/无合法下一槽/随机与非标准扩展），两条入口对同一输入结论一致（字段定位可读，不出现“5 段被接受但实际按月/按秒/随机触发”或构造成功但计算下一次时抛异常）。
- 合法表达式的计划槽与预期本地时区时刻一致；DST 日期行为与 S-05/B-01 一致。

---

## S-05 错过触发、工作日与日历不可用台账对账

**目标**：验证 FEAT-06/07：计划槽账实一致（统一 entries 分区与恒等式），`workday_only` 口径统一，多槽计划原子写入。
**负责人**：定时任务验收人员。
**前提**：可控制调度器暂停/恢复或构造 due 指针落后；准备 `workday_only=true` 与 `false` 两种 Schedule；可选模拟工作日历不可用；可预置部分冲突 Fire（模拟同一 occurrence 的历史台账不一致）。

1. 创建一个每分钟/每小时 Schedule，使调度器停顿超过 grace 窗口（跨多个计划槽），然后恢复；记录指针、当前时间与期间全部**已到期**本地计划槽（以及期间 DST gap）。
2. 查询 Fire 台账、事件与 Schedule 的 `occurrence_count`；核对：每个已到期槽恰好归属一次（FIRE 首槽 / MISFIRE 聚合 / 工作日或日历跳过 / DST gap 独立事件），并按设计恒等式核对 `occurrence_count 增量 = Fire 覆盖首槽数 + missed_count 总和 + DST gap 槽数`；检查 `recent` 窗口内最近合法槽被执行（其余聚合 MISFIRE），不补发更早错过的执行。
3. 创建一个每小时/每日且 `workday_only=true` 的 Schedule，使其在周末或法定节假日触发一次；再构造跨周末的错过区间后恢复。核对工作日判断只作用于已到期槽，未来槽不被提前消费/判跳过。
4. 模拟工作日历不可用（配置不可用日历/离线资源）触发一次。
5. 构造一个多槽恢复窗口中某一 Fire 唯一键**或** Execution 幂等键已被预置/并发写入的冲突场景，观察原子性与指针推进；确认不会出现“部分 Fire 已写但后续合法槽被跳过指针”，也不会静默关联一条未经验证的历史 Execution。

**预期**：

- 每个已到期计划槽恰好归属一次：无 Fire 记录丢失，无重复执行；`occurrence_count` 恒等式严格成立；`max_occurrences`/`until` 在枚举阶段截断、按新计数正确触发；DST gap 仅计槽与事件，不计入 missed_count。
- 非工作日到期槽不执行任务，台账原因为非工作日或明确的聚合口径（不会误记为普通 misfire）；未来槽不被提前判定/消费。
- 日历不可用时 fail-closed 不执行，跳过原因明确可查（不是静默成功或猜测为工作日）。
- 多槽计划写入为原子单元：Fire **或 Execution** 任一非预期唯一键冲突导致整计划回滚并重读权威状态，不部分推进指针、不跳过尚未处理的合法槽、不静默关联未验证历史 Execution；重读后仅当原指针/Revision/状态/有效租约仍全部匹配才标 `FIRE_CONFLICT`，否则按权威变化视为 superseded；异常冲突转为可见待处理/告警而非热循环。

---

## S-06 投递通道在 Fire 准入被校验

**目标**：验证 FEAT-08：PUSH 路由失效/通道不支持时 Fire 准入失败。
**负责人**：定时任务验收人员。
**前提**：准备一个 PUSH 的定时任务（确认时路由与绑定有效）；测试环境可停用路由/删除绑定或构造不在出站通道词表中的路由通道。

1. 确认 PUSH Schedule 后，使冻结的投递路由变为失效/不可用（如禁用 bot/删除绑定/使路由非 ACTIVE）或通道不再属于出站通道。
2. 等待下一次 Fire 触发，查看 Fire 与 Schedule 状态、任务中心可见原因。
3. 恢复/修复路由后按需 resume（或等待下一次触发的行为按既有准入规则）。

**预期**：

- 到期 Fire 写 `FAILED_ADMISSION`（或等价准入失败台账），不创建 Execution（任务中心不出现执行）；原因可从台账/待处理提示读取；CRON 进入待处理需修复，ONCE 进入终止（按现有规则）。
- 不会出现“任务执行完成后才在投递阶段报通道不支持”的路径。

---

## S-07 同刻大批到期：吞吐、去重与跳过预检

**目标**：验证 FEAT-09/10/14：同刻大量到期快速受理、多副本单次准入、跳过路径不调用材料解析。
**负责人**：定时任务验收人员 + 性能/并发验收人员。
**前提**：隔离环境起 2 个 Worker 副本；准备可统计 Console 材料解析调用次数的探针/日志；构造 K（如 50/100，视环境能力）个在同一时刻到期的 SKILL 或 REMINDER Schedule（同一用户或分散多用户，记录配额设置）；另准备部分注定被跳过的任务（例如超额 quota、或 `SKIP_IF_RUNNING` 已有阻断执行）。

1. 记录当前时间与 K 个 Schedule 的 `next_fire_at`，等待同刻到期；记录 Console 材料解析调用次数与时间、Worker 调度日志/指标。
2. 查看 Fire/Execution 台账：K 个（或配额内）是否都按计划时刻记账，是否存在重复 Fire/Execution；重复准入是否未发生（数量与去重前对比）。
3. 查看注定跳过项的 Fire 是否 `SKIPPED(QUOTA/OVERLAP)` 且没有对应材料解析调用。
4. 观察执行阶段：**只有可用进程槽位数量**的任务并发在跑（按现有 `WORKER_EXECUTION_CONCURRENCY×副本数`），其余 `QUEUED` 按顺序等待；记录首条开始与最后一条状态。
5. 触发一次预检后状态翻转的场景（如预检时配额满、写事务前释放额度）：观察该 occurrence 不被错误跳过；确认它**复用当前 claim/lease** 完成正式准入并写入，不释放租约形成同轮热循环，也不产生重复 Fire/Execution。

**预期**：

- 同刻到期任务没有被误判 misfire；Fire 创建在配置的有界并发下完成，无重复材料准入（正常无租约过期/崩溃时）；跳过预检不发 Console 解析网络调用；预检竞争不丢任务、不错误 SKIP、不热循环（复用当前 claim，不引入 growing `seen` 列表）。
- 执行并发不超过槽位上限，排队任务按既定顺序领取；配额/跳过原因可从台账查看。

---

## S-08 确认预览展示模式与执行内容

**目标**：验证 FEAT-12：用户在确认前能看到内部模式与执行内容。
**负责人**：定时任务验收人员 + 消息/文案验收人员。
**前提**：准备 REMINDER、SKILL_PLAN（参数化 Skill）、AGENT_TURN 三种 Draft（分别由对话触发），准备中英文 locale；准备含 markdown 特殊字符/较长内容的 instruction/prompt。

1. 发起创建对应 Draft 的对话，查看聊天确认预览文本。
2. 逐项核对预览是否展示：模式（提醒/固定 Skill/智能体回合）、执行内容、依赖**业务名称**（如 Skill 名称/工具业务名称，而不是 UUID/原始 allowlist/内部工具标识；无法取得名称时只显示数量）、预算来源、投递目标、首次触发时间与计划/时区（WORKDAY 若适用）。
3. 切换语言重复检查；检查长文本/特殊字符是否被截断/转义且关键信息仍可读。
4. 确认前尝试由模型同轮自确认（如构造），确认无法绕过用户确认；确认后检查生效 Schedule 与预览一致。

**预期**：预览明确区分三种模式与执行内容（用户可据此发现模型把“需要总结”选成固定 Skill 等语义误选）；文案来自消息目录、无密钥/内部 ID/UUID/内部工具标识泄露；确认授权链不变；`SchedulePreview.dependency_labels` 可用且缺省为空保持兼容。

---

## S-09 Draft 过期读面、确认、清理与幂等重放

**目标**：验证 FEAT-13：过期状态可见、确认报过期、清理有界且重放不变。
**负责人**：定时任务验收人员 + 数据保留验收人员。
**前提**：平台设置 `confirmation_ttl_sec` 可短时设置（测试后恢复），`max_draft_history_days` 可设置为较小测试值；准备可触发幂等重放的客户端（同 Idempotency-Key + 同请求体）。

1. 创建 Draft 后等待超过 TTL，不确认；调用 Draft 读面查看 `status`/`expires_at`。
2. 对该 Draft 发起确认：应返回过期错误；确认任务列表无新 Schedule，Draft 无半条生效配置。
3. 用一个已成功确认的 Draft 的记录，在过期/取消后以相同幂等键与相同请求体重放：应返回首次确认响应（不因状态变化改变幂等结果）。
4. 运行保留清理循环（或等待其节拍），查看过期 PENDING 是否转为 EXPIRED、超过 `max_draft_history_days` 的终态（EXPIRED/CANCELLED/REJECTED）Draft 被有界清理且关联提交记录保留（`schedule_draft_id` 摘除）、CONFIRMED 不被误删。
5. 查看清理日志/指标计数与批次可对账；检查 Draft 读取路径的 SQL 次数，确认没有额外的 `database_now` 独立查询往返（同一条查询返回/派生有效状态）。
6. 确认清理/读面索引变更（若有）已通过 `EXPLAIN` 验证，未引入不必要的索引写放大。

**预期**：过期 Draft 读面不再显示可确认的 PENDING；确认稳定返回过期错误；清理有界、分批、仅清理允许的终态；幂等重放行为不变；无 FK 错误或业务审计丢失；Draft 读取不新增独立数据库往返。

---

## S-10 长历史下的任务列表/详情最近 Fire 查询

**目标**：验证 FEAT-15：列表与详情最近 Fire 查询有界。
**负责人**：定时任务验收人员 + 性能验收人员。
**前提**：为若干 Schedule 准备较长历史（可通过既有测试数据生成或缩短保留期前的历史 fixture，确保单个 Schedule 有大量 Fire，如数千/数万行）；可查看 SQL 执行计划/数据库统计。

1. 打开任务列表（含多个高频 Schedule）与单任务详情，记录接口耗时与数据库扫描统计（`EXPLAIN (ANALYZE, BUFFERS)` 在测试库），确认使用 `LEFT JOIN LATERAL (... LIMIT 1)` + 既有 `uq_schedule_fire_occurrence` 反向索引扫描；记录扫描行数/Buffer 读取。
2. 增大历史行数/保留天数后重复测量；确认扫描行数/读取基本不随历史行数增长（不是仅返回行数少但底层扫描全部历史）。
3. 核对返回的最近 Fire 信息（状态、跳过原因、missed/DST/执行状态/时长/产物数）与逐条查询结果一致；确认未新增不必要的 Fire 索引造成写放大。

**预期**：查询按分页 Schedule 数逐项索引取最新一条（扫描与读取有界，不随历史行数增长）；返回字段语义与原实现一致；任务详情/历史接口正确。

---

## S-11 性能门禁（硬条件）与同负载基线 A/B 对照

**目标**：验证设计 §2.5.3 的全部性能门禁（含 R-02~R-06、R2-01~R2-04、三次评审实施边界）为**任务完成硬条件**；复用 `runtime-pg-io-reduction` 的采集/对比能力，不新建性能框架；**历史基线数据不直接替代本需求同负载 A/B**。执行顺序（阻塞后续）：TASK-001 实现前当前版本基线采集 + 关键 SQL 查询计划 → 功能实现 TASK 相关 unit/integration/SQL 次数/关键并发测试 → 并发可靠性验证（多副本/租约/事务冲突/故障注入）→ 性能专项 TASK 本场景完整 A/B/真实 EXPLAIN/吞吐/P95/P99（Buffer、WAL、事务数、DB 耗时、吞吐全部实测，不能仅凭减少 SQL 条数判定下降/避免单项掩盖其他指标退化）→ 最终验收真实模型、自然触发、更新 Key、完整证据核对与真实业务场景复验。
**负责人**：性能验收人员 + 定时任务验收人员。
**前提**：隔离/等价环境（真实 PostgreSQL、Worker 多副本、Console 材料接口可计数）；可访问 `.code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/` 的采集脚本/基线能力（`run_profile_baseline.py`、`collect_idle_multi_replica_scenario.py` 等）；准备正常 AGENTIC Fire、稳定被 QUOTA/OVERLAP 跳过的任务、固定分页任务列表（长历史对比）、同刻批量到期 K 条 Schedule、Draft 读取样本、大量未来 Schedule + 少量到期 + 0/极少量坏 Revision 的领取测试数据、单任务低负载/同用户集中到期/多用户集中到期三种负载；记录运行前采集的本需求实现前基线。

**统一测量口径（必须写入证据）**：以成功处理 occurrence 为单位归一化 DB IO；分别报告 SQL 次数、事务数、Buffer 读取、WAL、DB 耗时；正常与跳过路径分开统计；三组负载分别覆盖；A/B 使用相同数据规模、索引、配置、并发和预热条件；同刻到期延迟从计划触发时间计到 Execution 创建完成（含排队等待），不只统计 Admission HTTP 耗时。

1. **正常 AGENTIC Fire IO**：同环境 A/B 对比预检共享统计定义后的批次只读查询与权威 `admit_fire`（含评估每日 Fire + 每日 Agentic Fire 合并为条件聚合是否更优，以 `EXPLAIN (ANALYZE, BUFFERS)` 实证；不优则保留原实现）；确认正常路径不因预检按 occurrence 翻倍 advisory/计数查询、不按用户做 N 次相关子查询；归一化总 IO 不增加且目标有实测下降。（覆盖设计门禁第 1 项）
2. **跳过路径**：稳定 QUOTA/OVERLAP 拒绝时 Console 材料解析调用为 0，Fire 台账/指针正确；正常/跳过分开报告 SQL/事务/DB 耗时。（门禁 2）
3. **多副本空轮询与局部分区**：按 `collect_idle_multi_replica_scenario.py` 思路对比 1 vs N 副本空闲轮询；Redis 正常单 leader；全部不可达时 PG 降级**跨周期持有**执行权，固定时间窗口累计业务扫描 ≤1/维护周期（错峰启动/错峰 tick 也不放大）；**局部分区**时至多 Redis leader + PG fallback 各一（≤2/周期）执行业务扫描、其余仅轻量 try；协调查询与业务扫描分别统计、查询量不随副本数线性放大；专用连接安全释放不挤占业务池；行锁/CAS 无重复状态迁移/事件。（门禁 3）
4. **领取查询计划（R2-03）**：大量未来 Schedule + 少量到期 + 零/极少量坏 Revision 的空轮询/领取，记录 `EXPLAIN (ANALYZE, BUFFERS)` 扫描行数、Buffer、耗时；验证 `OR current_revision_id IS NULL`/`NULLS FIRST` 是否破坏 `ix_task_schedule_due`；不提前加索引，退化则记录并采用拆分查询/仅凭证据的最小索引。（门禁 4）
5. **最近 Fire 查询**：固定分页大小，历史 Fire 行数增长前后执行列表/详情，记录 `EXPLAIN (ANALYZE, BUFFERS)` 扫描行数/Buffer；确认为 LATERAL + 既有唯一索引的有界扫描，无新增 Fire 索引写放大。（门禁 5）
6. **同刻批量到期**：K 条同刻到期测量吞吐、P95/P99 与“计划触发→Execution 创建完成”端到端等待（使用延迟桶族指标），对比基线不回归；确认无重复准入（Console 调用数=occurrence 数，正常无租约过期/崩溃）且 claim 量不超过 `min(batch, admission_concurrency)`。（门禁 6）
7. **租约超时与锁后复核**：阻塞/终止持有租约副本直至租约过期（含 Schedule 行锁等待场景），确认旧持有者用锁后新语句复核并因栅栏拒绝写入（不提交过期结果），新持有者接管后恰好一次 Fire/Execution；确认不自动续租。（门禁 7）
8. **预检竞争**：预检拒绝后写事务前恢复允许，确认固定事务顺序中零业务写入退出（含前置 MISFIRE 不提交）、冲突计数正确、复用当前 claim/lease 完成正式准入，不热循环/不丢失/不重复执行。（门禁 8）
9. **多槽冲突**：分别预置 Fire 唯一键冲突与 Execution 幂等键冲突，确认整计划回滚重读权威状态、不跳过最近合法槽、不静默关联未验证历史 Execution；重读条件（原指针/Revision/状态/有效租约仍匹配）才标 FIRE_CONFLICT。（门禁 9）
10. **max_occurrences / until 枚举截断**：任何聚合窗口（含 stale+recent、工作日跳过、DST gap）不得超消费；核对恒等式与结束状态。（门禁 10）
11. **Draft 读取**：记录 Draft GET/确认前 SQL 次数，确认单查询派生有效过期状态、无独立 `database_now` 往返；清理/过期查询计划经 EXPLAIN 验证，索引按需最小化。（门禁 11）

**预期**：11 项门禁全部有同环境基线、真实采集数据（SQL/事务/Buffer/WAL/DB 耗时、EXPLAIN、P95/P99）与对照结论，并覆盖单任务低负载/同用户集中到期/多用户集中到期；不达标项必须整改后复测，不以“返回行数少”或静态估算替代扫描量/IO 证据；性能门禁未过/证据不足不得宣告任务完成。

---

## E-01 真实凭据轮换竞争：安全释放与显式失败

**目标**：验证 FEAT-01：真实轮换竞争仍安全，不拿新 Key 消费旧槽位。
**负责人**：定时任务验收人员 + 模型容量验收人员。
**前提**：定时 AGENTIC 任务触发时，在冻结引用后、解析/发送前制造凭据 revision 前进或成员-凭据对变化（或使用既有测试缝注入轮换竞争）；准备可观察容量预占/审计的测试环境。

1. 让任务冻结当前池成员版本并进入凭据解析/预占窗口。
2. 在窗口内轮换凭据（更新 revision）或改变成员-凭据关系。
3. 观察任务结果、容量预占释放证据、审计/事件与日志。
4. 重复执行一次未发生轮换的正常任务作对照。

**预期**：

- 旧引用解析收到版本不符时按设计释放未发送预占（不留占用/不超发），按有界重选或显式返回 `MODEL_CREDENTIAL_CHANGED`；不会用新 Key 消费旧槽位。
- 任务日志/诊断包含非密钥的成员/凭据标识与期望/实际版本，用户可见错误码稳定；下一次新 Fire 重新受理后正常执行（对照 S-01）。
- 正常对照任务不受影响。

---

## E-02 摘要模型不可用：准入显式失败与恢复

**目标**：验证 FEAT-02：配置的摘要模型不可用时显式失败，不静默不摘要。
**负责人**：定时任务验收人员 + 模型池验收人员。
**前提**：AGENTIC Agent 配置了 `compaction.summary.model_ref`；让该摘要模型缺失/被软删/禁用，或无可用凭据（分别测试或选其一）。

1. 在该状态下创建/确认定时任务 Draft 或等待现有 Schedule 下一次 Fire。
2. 查看 Draft 预检/确认或 Fire 准入结果与可见原因；确认没有创建执行或没有静默成功执行。
3. 恢复摘要模型（启用/绑定凭据）后修复/恢复 Schedule 并再次触发。
4. 另构造一个已受理执行的历史快照使其摘要模型定义不完整/不可解析（模拟升级前旧快照）触发/恢复执行，查看执行期行为。
5. 让摘要模型在运行期调用失败/返回非法摘要，观察上下文压缩降级与主任务结果。

**预期**：

- 新任务准入显式拒绝（原因对应模型缺失/禁用/凭据缺失且永久分类），CRON 进入待处理、ONCE 结束；用户能看到修复动作提示。
- 恢复后新 Fire 成功，摘要层按 S-01 生效。
- 已受理旧快照摘要目标不可解析时**不终止任务**：保留原始上下文、跳过摘要层、不回退主模型，记录 warning 与 `context_compaction_total{layer="summary"}` 指标，主任务继续完成。
- 运行期摘要调用失败沿用既有降级机制，主任务继续完成；降级均可见。

---

## E-03 坏 Revision / 非法 recurrence：不热循环、转待处理可见

**目标**：验证 FEAT-10：坏数据不被无限重试，不饿死其他 Schedule。
**负责人**：定时任务验收人员 + 数据修复验收人员。
**前提**：隔离库中构造三类 ACTIVE Schedule（或通过测试夹具注入）：① `current_revision_id` 指向不存在/被删除的 Revision；② **`current_revision_id IS NULL`**（含 `next_fire_at` 非空与为空两种情况）；③ Revision 中 recurrence 非法（如非法 cron 字符串/坏时区，模拟历史脏数据）。同时准备若干正常到期 Schedule。

1. 启动/运行调度器多轮（多副本），观察坏 Schedule 选择频率、日志/指标与其他正常 Schedule 的处理情况。
2. 查看坏 Schedule 的状态、`attention_reason`（`REVISION_MISSING`/`RECURRENCE_INVALID`/`SCHEMA_INCOMPATIBLE` 等）、事件与 `next_fire_at`。
3. 修复撤销条件（更新 Revision/恢复数据）后执行 resume，观察是否重新计算指针并正常触发。

**预期**：

- 三类坏 Schedule（含 `current_revision_id IS NULL`）都被明确领取并转 `NEEDS_ATTENTION`，写入原因与事件、`next_fire_at` 清空；不再每轮重复占用批次/热循环，其他正常 Schedule 不被饿死。
- 修复并 resume 后从当前时刻正确重算下一次触发，不补发坏期间 occurrence。

---

## E-04 多副本去重准入与崩溃恢复

**目标**：验证 FEAT-10/14：多副本同 occurrence 单次准入、单次 Fire/Execution，租约过期可恢复。
**负责人**：定时任务验收人员 + 并发/故障验收人员。
**前提**：隔离环境起 2 个 Worker 副本，均可访问真实 PG；准备少量同时到期的 Schedule；可统计 Console 材料解析次数；可在 claim 后、写 Fire 前阻塞/杀死持有副本（测试缝或故障注入）。

1. 启动两副本等待同一批 due Schedule，记录 Console 材料解析调用数、Fire/Execution 行数。
2. 核对每个 occurrence 只有一条 Fire、至多一条 Execution，正常无租约过期时材料解析次数等于 occurrence 数（不因副本数翻倍）。
3. 在持有租约的副本完成准入前终止该副本（或阻塞至租约过期，包括让 drain 的固定 moment 早于真实租约过期时刻），观察另一副本在租约过期后接管处理，最终每个 occurrence 仍只有一条 Fire/Execution，无半条事实。
4. 在写事务前模拟暂停/取消/更新使行状态、revision 或原始扫描指针改变，确认旧副本丢弃准入结果、不写入过期结论；也构造 lease 已过期但旧持有者随后尝试写入，确认全栅栏（status/revision/原始指针/owner/`lease_until > PG now`）拒绝写入。
5. **锁等待复核**：制造 Schedule 行锁被其他事务持有并在写事务等待期间使租约过期，确认写事务在获得行锁后用**新的 SQL 语句**取得锁后 PG 时间复核租约（而非使用锁查询语句的 `statement_timestamp()`），过期时零写入拒绝。
6. **配额锁等待复核**：让另一事务持有同一用户的配额 advisory lock（`pg_advisory_xact_lock` 对应 key）超过本任务租约窗口；本任务获得 Schedule 行锁并通过初检后在等待配额锁时租约过期；确认在获得配额锁后、首次业务写入前完成最终租约复核（合并到已有 SQL 取 PG 当前时间、不新增往返）并因租约过期零写入退出、留 `lease_lost` 指标；不需要续租机制。
7. 核对写入栅栏绑定的 `next_fire_at` 是领取时原始扫描指针，而非聚合后选中的最新执行槽；确认领取量不超过 `min(scheduler_batch_size, scheduler_admission_concurrency)`，没有领取后长时间排队耗租约的任务。

**预期**：

- 多副本正常路径不重复准入；租约领取/过期/写复核使用 PG 当前时间（不受固定调度 moment 影响）；唯一约束/CAS 与 token/时间栅栏始终生效。
- 副本崩溃或租约过期后可被接管，最终恰好一次执行；过期持有者不得提交结果；不会出现 Fire 无 Execution 或反向。
- 生命周期竞态下不会用过期准入结果覆盖新状态；锁等待后仍以新语句锁后时间复核租约；不自动续租也能通过领取量限制与预算避免普遍过期。

---

## E-05 Redis/leader 不可用 + 过期/残留执行不阻断后续 Fire

**目标**：验证 FEAT-11：维护循环 Redis leader + PG 协调降级为**有界重复扫描**（不追求跨 Redis/PG 绝对单 leader），故障期间不变量仍推进且不随副本数放大扫描；advisory lock 连接生命周期安全。
**负责人**：运维/故障验收人员 + 定时任务验收人员。
**前提**：隔离环境起多副本 Worker（至少 3 个，且**错峰启动/错峰 tick**）；可注入 Redis 不可用/leader 获取失败及**局部网络分区**（部分副本可达 Redis、部分不可达）；构造一个 `RUNNING` 且租约已过期的执行、一个 `QUEUED`/等待但已过绝对 deadline 的执行；准备同 Schedule 的后续到期（`SKIP_IF_RUNNING`）与普通到期任务；可统计协调查询数、各副本业务扫描执行次数与专用连接数；可观测固定时间窗口（如 5 个维护周期）的累计业务扫描次数。

1. Redis 健康时观察各维护循环只有一个 leader 执行（非 leader 副本不扫描维护表）；记录基线协调/扫描查询量。
2. 使 Redis leader 选举不可用（或模拟 leader 获取失败），同时让上述残留执行超过租约/期限；观察各副本：仅一个通过 PostgreSQL advisory lock 获得降级执行权，并**跨维护周期持续持有**该执行权与专用连接（不是每 tick 抢/放）；其余副本每 tick 仅做轻量 try-lock 查询，不重复扫描业务表。
3. **错峰启动/错峰 tick 验证**：让副本 A/B/C 以不同相位启动并模拟 tick 错开（如 0.000s/0.100s/0.200s 形状），在固定时间窗口统计累计业务扫描次数：全部 Redis 不可用时每个维护周期 ≤1 次扫描（不因 3 个副本错峰变成 3 次）；分别统计协调查询与业务扫描（`maintenance_leader_coordination_total`/`maintenance_scan_total`）。
4. 模拟**局部网络分区**（Worker A 走 Redis leader、Worker B 不可达走 PG fallback）：确认一个维护周期内业务扫描执行者至多 2 个（Redis leader + PG fallback 各 1），非 3+；超过一个周期后 fallback 持有者探测到 Redis 恢复则释放回单 leader；查询量不随副本数线性放大；行锁/CAS 使状态迁移、事件、计数不重复。
5. 观察 deadline sweep / reclaim / human timeout 是否仍能收尾/重排残留执行；查看日志/指标与查询量对比。
6. 在降级执行期间注入取消/异常/连接断开，确认 advisory lock 被显式解锁或连接被 invalidate 终止，**带锁连接不返回连接池、不长期挤占业务连接池（专用连接预算）**；后续可正常获取/释放；未获得降级权的副本不持有任何维护专用连接。
7. 触发同 Schedule 的后续 Fire，观察是否不再因残留执行长期 `SKIPPED(OVERLAP)`。
8. 恢复 Redis，确认持有者释放 PG 降级权、关闭专用连接并回到 Redis 单 leader 且租约栅栏无回归（旧执行无权写终态，新持有者正常收尾）；保留清理/工作区维护等破坏性循环仍 leader-only。

**预期**：

- Redis 正常时保持单 leader；Redis 不可用/局部分区时 PG 降级执行权跨维护周期保持，固定窗口累计业务扫描次数有界（全故障 ≤1/周期、分区 ≤2/周期），错峰 tick 不放大扫描次数；允许有界重复但不重复状态迁移/事件；协调与业务扫描分别可统计；过期任务仍能被安全回收/收尾，后续 Fire 不再被长期阻断。
- 专用连接不挤占业务池；解锁失败/取消/断连时不泄漏带锁连接；Redis 恢复后释放降级权回单 leader；恢复后无重复终态/无越权写；无新表/新中间件。

---

## E-06 跳过预检不调用材料解析与竞争重试

**目标**：验证 FEAT-09：跳过路径前置、竞争不丢不误杀。
**负责人**：定时任务验收人员。
**前提**：构造配额已满的用户或存在阻断根执行的 `SKIP_IF_RUNNING` Schedule；可监听/统计 Console 材料解析调用；可在预检与写事务之间释放配额/完成阻塞执行。

1. 在配额已满/存在阻断执行时等待到期，确认 Console 材料解析调用未发生（或显著为零），Fire 记为 `SKIPPED(QUOTA/OVERLAP)` 并记录原因/载荷，指针推进。
2. 在预检判定拒绝后、写事务开始前制造状态变化使条件恢复允许（如结束阻断执行或调大配额）；观察该 occurrence 结果、claim/lease 生命周期与当前 drain 处理。特别构造一个同时含 MISFIRE 条目与 FIRE 条目的计划，确认竞争恢复时**任何业务写入（包括前置 MISFIRE/其他 skip Fire/事件/计数）都未提交**。
3. 记录日志/指标中竞争事件，确认没有把已允许的 occurrence 写成 SKIPPED、没有释放租约同轮热循环、也没有重复执行。

**预期**：

- 真正跳过不发生材料解析网络调用；跳过台账/指针/计数正确；预检与权威配额共享统计定义、预检不取 advisory lock、只按批次分组一次性只读聚合。
- 预检竞争时在固定事务判定顺序中**零业务写入退出**并**复用当前 claim/lease** 完成一次正式准入并写入（或按最新条件权威跳过）；不释放租约形成同轮重复领取，不丢 occurrence、不产生重复 Fire/Execution、不出现热循环、不残留前置 MISFIRE 台账。

---

## B-01 Misfire 边界、DST、ONCE 与结束条件

**目标**：验证 FEAT-06/07/05 的纯计算与落库边界一致性。
**负责人**：定时任务验收人员/开发自测复核。
**前提**：可通过受控时钟或测试夹具设定 `next_fire_at`、`now`、`grace`、时区与策略；准备以下组合：
① 指针正好在 `now - grace` 边界；② 指针落后使窗口包含边界后已到期槽；③ 每分钟/多槽短间隔窗口；④ 跨 DST 春季 gap 与秋季 fold（如 `America/New_York` 或 `Asia/Shanghai` 可用时区按既有测试时区）；⑤ ONCE `run_at` 超过 grace / 在 grace 内；⑥ `until` / `max_occurrences` 正好落在错过区间/最后槽（含窗口内槽数超过剩余次数）；⑦ `workday_only` 与跨周末窗口（含未来槽不应被提前判定）；⑧ 单次计划窗口内同时包含 MISFIRE 组与应当正常执行的最近槽。

1. 逐组运行/触发调度，查询 Fire（含 SKIPPED/MISFIRE/NON_WORKDAY/CALENDAR_UNAVAILABLE）、DST 事件、`occurrence_count`、`next_fire_at`、`end_reason`。
2. 对照预期槽清单核对每个槽归属与计数公式：**`occurrence_count 增量 = Fire 覆盖的首槽数（每个 Fire 行 1）+ missed_count 总和 + DST gap 槽数`**；DST gap 仅计槽与独立事件，不计入任何 Fire 的 missed_count。
3. 检查 ONCE 错过是否进入终止（不可被 resume 复活）；`until`/`max_occurrences` 结束时无僵尸 ACTIVE 无 next 指针，且枚举阶段即截断、不发生超消费。
4. 对“MISFIRE 组 + 最近应执行槽”混合窗口，确认最近合法槽生成 FIRE 并创建 Execution，其余已到期槽聚合 MISFIRE；再分别构造该窗口内某 Fire 唯一键已存在、Execution 幂等键已存在的冲突，确认整计划原子回滚/重读，不跳过最近合法槽、不静默关联未验证历史 Execution。
5. 对 `workday_only` 场景确认只对已到期槽应用日历判定，未来槽不被提前消费/判跳过；日历不可用时 fail-closed 且可见。

**预期**：所有边界槽不静默丢失、不重复计数；DST gap 只写事件不伪造 Fire且不计入 missed_count；fold 只按策略首次；ONCE 错过终态正确；结束条件与枚举截断一致；工作日仅作用已到期槽；多槽计划冲突整体回滚不丢合法槽。

---

## B-02 诊断与预览的脱敏/基数边界

**目标**：验证 FEAT-16/12/secret 约束：诊断与预览不泄露密钥，指标 label 有界。
**负责人**：安全/日志验收人员 + 定时任务验收人员。
**前提**：准备含疑似密钥模式（如 `sk-...`、`Authorization: Bearer ...`、DSN 形态）的 instruction/prompt/参数与正常 Draft；触发凭据版本不符失败与准入失败；可查看 Worker 日志、指标 `/metrics`、API-09 内部错误响应与任务中心/推送内容。

1. 提交含疑似密钥的 Draft：应被秘密扫描拒绝（字段/类别提示，不回显原文）。
2. 触发凭据版本不符、摘要模型缺失、投递通道失效等失败，查看内部错误响应、Worker 日志、任务诊断与用户可见推送/任务中心文案。
3. 抓取 `/metrics` 与指标日志，检查新增指标 label 取值是否闭集、是否包含 UUID/正文/租户敏感信息；确认准入时延使用可计算 P95/P99 的延迟桶族（`_le_*`/`_sum`/`_count`），不是仅最近值 gauge。
4. 创建正常三种模式 Draft，查看确认预览文本与结构化预览，检查模式/内容/依赖业务名称是否正确，是否泄露 key/UUID/内部工具标识或未转义注入 markdown。

**预期**：

- 密钥/凭据明文/敏感载荷不出现在 Snapshot、预览、日志、指标、错误 data/任务文案；诊断只含允许的非密钥定位字段（成员/凭据 ID、版本、原因码），且不进入用户预览/推送。
- 指标 label 为封闭枚举/固定值；预览依赖展示业务名称（不展示 UUID/内部 key/内部工具标识，无名称时仅显示数量）；文本转义且长度有界；消息内容按 locale 来自消息目录。

---

## S-12 Skill stdout/stderr 超限：准确诊断、完整产物登记、关联补救与导出统计

**目标**：验证 FEAT-17：Skill 输出流超限时平台准确识别为 `SKILL_STDOUT_LIMIT`；仅在可信完成事实证明进程自然完成且完整性可验证时登记产物并可补救；模型经 `deliver_artifact` 确认交付本次失败调用产生且覆盖全部必需产物的不可变版本后解除 pending 且终态无矛盾脚注；强制终止/完整性未知仅诊断；导出统一分类与失败证据一致。
**负责人**：Skill 执行验收人员 + 任务/聊天验收人员 + 导出验收人员。
**前提**：隔离环境/批准的 staging，真实 Runtime/Worker/Console 与真实模型/工具；准备测试 Skill：（A）在 `SKILL_OUTPUT_DIR` 完整写一个合法交付文件（如 500KB JSON），向 stdout 输出超限内容（>沙箱输出上限）后自然退出 `exit_code=0`；（B）输出超限后仍持续运行被宿主强制终止，同时输出目录有文件；（C）输出两个必需产物后超限，模拟多必需交付物场景；目标会话有可交付通道（WebChat 或企微）；可查询 `tool_call_audit`、artifact、事件与执行导出包；开启记忆整理以观察 Run 结束后模型调用。

1. 分别从聊天与任务/Agentic Skill（Worker）入口触发 Skill A 与 B；两条路径都必须执行并记录（不得“如环境允许”跳过 Worker）。
2. 查看工具结果、`tool_call_audit`、导出包 `calls.csv`/`failures.csv`：确认 `business_status=FAILED`、`failure_layer=CONTENT`、`output_truncated=true`、`error_code=SKILL_STDOUT_LIMIT`（不是泛化 `SKILL_EXECUTION_FAILED`），`error_message`/`diagnostic` 包含“技能标准输出或错误输出超过限制”与 `output_notice`；即使 `exit_code=0` 也能明确归因；同参数尝试被 BLOCK 防重复。
3. 检查 A（自然完成、完整）与 B（被强制终止、完整性未知）：A 的完整产物自动登记为 `OUTPUT` artifact（`artifact_id`/不可变版本非空，tool result 的 outputs 带回引用，大小/checksum 一致）；B 的扫描文件不得登记为可下载 `OUTPUT`/不得返回 artifact_id，仅作为诊断保留。Runtime 与 Worker 结果一致。
4. **补救关联判定矩阵**：对 A/C 失败后依次验证：
   - 交付失败调用产生且不可变版本一致的完整产物（artifact_id 或路径交付，若路径被覆盖为其他版本则否）→ 仅当失败调用全部必需产物均已确认交付才解除 `failure_pending`；
   - **部分产物登记失败**（C 场景中一个必需产物登记成功、另一个登记失败）：只交付登记成功的产物 → 不解除 pending；失败提示/诊断保留登记失败事实（需求产物数/相对路径/错误码），不可只按成功集合误判完成；
   - 同一产物重复交付多次 → 已完成产物数量不增加，不能替代未交付的必需产物；
   - 多产物场景先只交付其中一个 → 不解除；补齐其余后才能解除；
   - 交付同一 Run 的其他产物、历史产物、同路径覆盖生成的其他版本、结果 `UNCONFIRMED` 的交付 → 不解除，pending 继续披露；
   - 普通 Skill 执行失败（非输出边界 CONTENT failure）后交付文件、B/目录限额/路径错误失败后交付文件 → 不解除；另一次同工具执行其他 Skill 成功 → 不解除原输出失败；
   - 强制终止（B）留下的不完整文件尝试通过 `deliver_artifact(path=...)` 交付 → 拒绝重新登记/交付，不得绕过共享资格判定；
   - 输出失败同时存在未验证写/安全 gate → 即使输出失败 pending 解除，未验证写/安全 gate 约束仍保留。
5. **恢复与重放状态机**：对多产物场景在“已确认交付部分产物”后制造进程重启/Checkpoint 恢复，再确认交付剩余产物 → 已交付集合保留并最终解除；全部交付后经事件重放恢复 → `failure_pending` 仍为 false；新失败替换旧失败后恢复/重放 → 不继承旧失败已交付集合；缺少关联证据的重放 → 保守保持 pending。A 全部必需产物确认交付后查看 Run 终态与用户最终回答：正文准确说明结果且**不再出现**“补充说明：说明：技能执行失败。下一步：…请联系管理员”之类矛盾/重复脚注；失败提示若出现也应为具体的输出超限说明；`failure_pending` 已解除但审计仍保留失败证据与未验证写证据。
6. 打开执行导出包：确认 `failure_evidence` 非空且与 `diagnosis`/`failures.csv` 一致（含 `SKILL_STDOUT_LIMIT`/`output_notice`/`output_truncated`），成功 Run 可含已补救历史失败但 `decisive_failure=null`；`model_calls` 中 Run 结束后（如记忆整理）的调用明确标 `POST_RUN`，Run 内摘要压缩/主模型调用标 `RUN`（即使模型池 workload=BACKGROUND 也按业务归属或时间辅助分类，不因 BACKGROUND 直接归 POST_RUN），导出说明分类依据与限制；`summary.model_call_count`、`total_model_latency_ms`、模型重试 `retry_count`、`slowest_steps` 中模型调用、任何模型 Token 汇总只统计 `RUN`（与逐条 RUN 调用求和一致）；无密钥/Prompt 正文泄露。

**预期**：

- 错误原因准确可见（`SKILL_STDOUT_LIMIT` 不折叠为 `SKILL_EXECUTION_FAILED`，文案涵盖 stdout/stderr），审计/导出含 `output_notice`/`output_truncated` 诊断，`exit_code=0` 不造成归因矛盾。
- 仅可信完成事实证明自然完成且完整性可验证、契约已通过（或无显式契约）的合法产物自动登记并可交付；强制终止/完整性未知/契约截断无法验证不登记、不可补救；Runtime 与 Worker 一致（Worker 为必验）。
- 完整补救要求产物完整性可证明、必需产物集合非空且全部必需产物登记成功、全部对应不可变版本确认交付；登记失败/部分交付/重复交付/其他产物/无关同工具成功不解除；状态随 Checkpoint/事件重放保留，新失败不继承旧集合；安全 gate/未验证写证据不受影响；解除后终态无矛盾失败脚注。
- 导出一次投影分类口径统一（BACKGROUND 不单独判定 POST_RUN），Run 汇总不含后置/未知归属误判，`failure_evidence` 与确证失败一致且成功 Run 不虚构 `decisive_failure`；无敏感信息泄漏。

---

## E-07 输出目录限额/路径错误与组合故障：始终优先拒绝登记与补救

**目标**：验证 FEAT-17 对输出目录限额/路径安全边界保持且优先级最高、诊断准确，与输出流超限区分；Runtime 与 Worker 共用共享判定。
**负责人**：Skill 执行验收人员 + 安全/产物验收人员。
**前提**：隔离环境；准备测试 Skill：① 超过输出目录限额（文件数/单文件/总大小超过配置）；② 输出路径非法/含 symlink 越界；③ 同时出现 stdout 超限+输出目录超限；④ stdout 超限+路径非法；⑤ `exit_code=0`+输出目录超限；⑥ stdout 超限+显式结果契约失败（含已明确验证失败与因截断无法完成契约验证）；⑦ 两个必需产物中一个登记失败；可查看工具结果、审计、artifact 与产物目录。

1. 触发①～⑦组合场景，分别在 Runtime 与 Worker 路径执行；查看执行状态、`output_notice`/错误码/提示与产物登记结果。
2. 触发输出路径非法/越界（symlink 等），检查提示与拒绝行为。
3. 检查工具结果/审计/导出中的错误码、error_message 与诊断：目录限额保持 `SANDBOX_OUTPUT_LIMIT`、路径违规保持 `SKILL_OUTPUT_PATH_INVALID`，与 `SKILL_STDOUT_LIMIT` 区分且目录/路径优先级最高；提示具体可操作（缩小输出/修正路径），不显示泛化“技能执行失败/联系管理员”。
4. 确认①～⑥组合（含 `status=SUCCEEDED` 或带 `SKILL_STDOUT_LIMIT`）均不登记部分/非法产物为 `OUTPUT` artifact、不返回 artifact_id、不可作为 `deliver_artifact` 补救证据（即使确实交付成功也不解除 pending）；⑥中因输出截断无法完成契约验证时，主错误可显示 `SKILL_STDOUT_LIMIT` 但不得认定为契约通过，保守保持不可登记/不可补救；⑦中一个必需产物登记失败时诊断保留失败事实，交付另一成功产物不解除 pending；不因 stdout 修复放宽既有契约；Runtime 与 Worker 行为一致。
5. 验证未触发 `deliver_artifact` 时对应 content failure 的 pending failure 正常保留/披露；强制终止/不完整文件不能经 workspace path 重新登记绕过共享判定；不泄露敏感内容或内部路径。

**预期**：

- 输出目录限额/路径错误（含各种组合故障）保持“部分输出不登记/拒绝且不可补救”的边界，目录安全判定始终优先，错误码与提示准确可操作，与 stdout 超限明确区分。
- 不会把目录限额/路径错误误报为 stdout 超限或允许登记；不泄露密钥、正文或宿主路径；Runtime/Worker 共用共享判定且行为一致。

---

## 验收记录模板（每个场景）

| 项 | 内容 |
|---|---|
| 场景 ID | S-/E-/B- |
| 执行人 / 日期 / 环境 | |
| 运行标记 / 相关 ID（非密钥） | |
| 步骤与证据（截图/日志/查询结果） | |
| 结论 | 通过 / 失败 / 缺失环境（owner） |
| 备注 | |
