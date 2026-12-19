---
design_template: full
---

# 定时任务健壮性修复 · 后端设计

## 1. 文档控制

- 2026-12-19 · v0.8 实施前最终边界收口（TASK-019：必需产物全部登记成功才可补救、FailureState 随序列化/Checkpoint/事件重放恢复且关联判定优先于同工具成功清除、BACKGROUND 不直接归 POST_RUN、结果契约三态与截断无法验证保守不可补救） · [PRD](scheduled-task-hardening.prd.md) · [人工验收场景](scheduled-task-hardening.scenarios.md)
- 2026-12-19 · v0.7 FEAT-17 最终复核收口（产物完整性可信完成事实、共享输出登记资格与目录安全优先、交付事实与失败调用产物关联匹配后才解除 pending、导出统一调用归属投影与失败证据 Console 侧投影） · [PRD](scheduled-task-hardening.prd.md) · [人工验收场景](scheduled-task-hardening.scenarios.md)
- 2026-12-19 · v0.6 任务计划评审收口（统一租约时间口径只用 `statement_timestamp()`；TASK-001 真实基线完整性门禁、关键 DB 测试防 skip 门禁、依赖顺序/共享文件与独立发布边界、场景 S-13、最终验收严格判定与 S-01 CRON 周期触发） · [PRD](scheduled-task-hardening.prd.md) · [人工验收场景](scheduled-task-hardening.scenarios.md)
- 本需求为单域后端/运行时变更（Console 准入材料、Worker 调度/执行/读取/保留、Runtime authoring 预览与契约），**不改变前端页面交互**；确认预览正文由 Runtime 消息渲染，因此不另写 frontend design。
- 所有设计结论基于当前工作区代码事实（文件/函数/行号见各节）与适用 Spec；未验证项明确标注“未知/验证方式”。

### 1.1 责任人

| 角色 | 责任 |
|---|---|
| 开发负责人 | Console 准入材料、Worker 调度/执行/读取/保留、Runtime authoring/预览、契约与迁移 |
| 测试负责人 | 真实 PG 集成/并发/恢复测试、纯函数边界、性能门禁与场景验收 |
| 运维/平台 | 迁移、部署顺序、配置项（并发/租约）、指标与告警 |

### 1.2 修订历史

| 版本 | 日期 | 变更 |
|---|---|---|
| v0.8 | 2026-12-19 | 实施前最终复核三边界写入 TASK-019：① 完整补救增加“必需产物集合非空且全部必需产物登记成功”（登记失败保留所需数量/诊断、不缩小集合；重复交付不增加计数；强制终止文件不得走 workspace 路径重新登记绕过共享判定）；② FailureArtifactRef/已确认交付集合随 termination 序列化、agent/recovery 事件重放、execution_checkpoint/Worker 恢复保留，输出边界失败关联判定优先于同工具成功清除，新失败不继承旧补救集合；③ `BACKGROUND` 不单独归 POST_RUN，按记忆整理归属→主模型/Run 内摘要归属→时间辅助→默认 RUN 分类；④ 结果契约区分 PASSED/FAILED/UNVERIFIED_DUE_TO_TRUNCATION，截断无法验证时主错误可归因 SKILL_STDOUT_LIMIT 但保守不可登记/不可补救 |
| v0.7 | 2026-12-19 | FEAT-17 最终复核修正：① `deliver_artifact` 解除 pending 必须证明交付产物是本次失败调用产生、可证明完整且不可变版本一致的全部必需交付物，封装共享纯判定函数，扩展中立交付事实与失败产物引用；② stdout/stderr 超限后仅在可信完成事实（exit_code=0、进程自然完成未被宿主强制终止、结果契约通过）时允许登记/补救，否则仅诊断；③ 登记资格统一封装在共享 Skill 层并由 Runtime/Worker 复用，目录限额/路径违规始终优先，明确 `output_truncated` 与 `result_error_code` 与超限通知的优先级；④ 导出一次投影分类模型调用（优先可信归属/工作负载/专用事件→Run 结束时间辅助→未结束/缺时间默认 RUN 不误判后置），所有汇总共用分类，Task 保持自身口径并说明限制；⑤ `failure_evidence` 由 Console 既有诊断/工具审计投影按 tool_call_id 去重（不依赖 Runtime 应用层），成功 Run 不虚构 decisive_failure；⑥ TASK-019 加入 TASK-016 前置、既有 stdout 超限验收探针同步、真实 DB 集成测试用 `run_required_pytest.py`、新增 Skill 产物稳定规范 |
| v0.6 | 2026-12-19 | 任务计划最终评审修正：① TASK-001 声明测试必须包含真实基线完整性校验（真实产物/三负载/正常与跳过分开/PG 指标+EXPLAIN+环境版本/源码摘要/合成或缺失非零退出）；② 关键 DB 集成测试防 `pytest.skip` 静默通过（缺 DB/迁移/依赖视为环境阻塞，校验 executed/failed/skipped，不修改全局 pytest 默认行为）；③ 依赖/共享文件/独立发布顺序明确（TASK-002 独立发布边界与 S-13；003→004、010→011/012、013→014 顺序合并；010 依赖 008）；④ 任务文档 Paths/Spec-Refs/测试路径/迁移归属/验收证据脚本修正；⑤ TASK-018 严格 PASS 判定（FAILED/ENV_BLOCKED/NOT_RUN/缺证据不允许完成），S-01 改周期 CRON 以验证第二次自然触发；租约时间口径统一只用 `statement_timestamp()` |
| v0.5 | 2026-12-19 | 新增 FEAT-17（Run `3c3258ae-…` 复盘平台侧修复）：拆分 `SKILL_STDOUT_LIMIT` 与 `SANDBOX_OUTPUT_LIMIT` 通知/错误码并补齐错误目录与 failure hint；`skill_result_outcome` 按 output_notice 输出准确 error_code/诊断；stdout 超限但输出目录完整时仍登记合法输出（Runtime/Worker 一致），输出目录限额保持不登记部分产物；`failure_pending` 在输出边界 failure 后成功 `deliver_artifact` 时解除（保留技术证据），终态不再追加矛盾失败脚注；导出 Run 统计排除后置记忆整理模型调用、`failure_evidence` 补齐；新增 S-12/E-07 与 TASK-019 |
| v0.1 | 2026-12-19 | 基于 PRD、线上故障 `1021916e-f7ec-4d5f-85c6-5693d05ea96d` 与代码审查完成初稿，覆盖 FEAT-01~16 |
| v0.4 | 2026-12-19 | 三次评审实施边界：① 配额 advisory lock（`schedule_quota.py:121`）等待后的最终租约有效性复核（全部阻塞锁完成后、首次业务写入前；合并进已有 SQL 取 PG 当前时间，避免额外往返；E-04 增配额锁等待超租约测试）；② PG 降级执行权跨维护周期保持（单连接会话 advisory lock 持有至 Redis 恢复/退出，避免错峰 tick 每周期多次扫描；协调查询与业务扫描分开统计；E-05 增错峰启动/固定窗口累计扫描验收）；性能门禁分层执行顺序（TASK-001 基线与 SQL 计划先行阻塞）与 FEAT-01/02/03 优先、FEAT-01 独立可发布 |
| v0.3 | 2026-12-19 | 二次评审修订：R2-01 固定多槽写事务判定顺序、Execution 幂等冲突整计划回滚、预检竞争零业务写入；R2-02 claim_size=min(batch, concurrency)（去 *2）、租约预算覆盖全流程、锁后新语句复核租约、不自动续租；R2-03 预检与权威配额共享统计定义、评估合并日 Fire 计数、领取查询（含空 revision OR 条件）单独性能验证；R2-04 维护降级改为允许有界重复（全局 Redis leader + PG 降级至多各一执行者）、advisory lock 连接生命周期安全、不追求故障期绝对单执行者；性能门禁硬条件与分层执行/归一化口径；S-01 补已有任务更新 Key/池权重回归场景 |
| v0.2 | 2026-12-19 | 评审修订：R-01 摘要不可用降级不拖垮任务；R-02 多槽计划原子写入/冲突回滚/枚举阶段截断/工作日仅作用已到期槽；R-03 调度 moment 与 PG 时间分离、写事务全栅栏、预检竞争复用当前 claim；R-04 批量只读预检不拿 advisory、正常路径不翻倍 DB 查询；R-05 LATERAL 最近 Fire 复用唯一索引；R-06 维护循环 Redis leader + PG advisory 降级；R-07 CRON 词法白名单+可计算下一槽；R-08 current_revision_id 为空纳入坏行；补充简化项、性能门禁、OQ 定案与 DST gap 计数公式 |

---

## 2. 需求分析

### 2.1 需求概述

| 项目 | 内容 |
|---|---|
| 模块名称 | 定时任务健壮性修复 |
| 模块ID | MOD-SCHED-HARDENING |
| 所属系统/产品线 | Agent Worker / Console Platform / Agent Runtime（scheduled-task-v2） |
| 需求类型 | Bug 修复 + 可靠性/性能优化 |
| 业务背景 | 线上定时任务 1021916e 以 `MODEL_CREDENTIAL_CHANGED` 失败；复盘与代码审查发现 17 项确定性缺陷/口径问题 |
| 核心目标 | 修复确定性缺陷，保证到期台账与计划槽一致、依赖按真相准入、配额不可绕过、大突发调度有界可预期、诊断可归因；保留“每次 Fire 现解析依赖 + 不可变快照”语义，不增加正常路径数据库 IO |

### 2.2 痛点与价值

| 维度 | 内容 |
|---|---|
| 目标用户 | 定时任务业务用户（企微/WebChat/外部平台）、任务中心/平台运维管理员 |
| 当前问题 | 版本字段取错导致定时 AGENTIC 误失败；摘要模型快照不完整导致静默不生效；SKILL 被模型池耦合；配额可绕过；6 段/随机/无合法日期 CRON 被接受；misfire 边界槽丢失；投递能力 Fire 未校验；跳过路径仍做完整网络准入；多副本重复准入；坏行热循环；列表页无界查询；Draft 过期状态不落库 |
| 预期价值 | 消除线上误失败与静默降级；计划槽账实一致；配额/权限/投递边界可靠；大突发吞吐有界；正常 AGENTIC Fire 数据库 IO 较基线不增加并优化 |

**用户故事（来自 PRD）**

| 编号 | 用户故事 | 优先级 |
|------|---------|--------|
| US-01 | 模型池/凭据变更或摘要模型配置不让下一次计划无谓失败或静默不生效 | P0 |
| US-02 | 固定 Skill 定时不因无关模型不可用失败，数量配额不可绕过 | P0 |
| US-03 | CRON 严格 5 段，错过触发与工作日/日历口径可对账 | P1 |
| US-04 | 坏数据不热循环、多副本不重复准入、维护故障不长期阻断、列表查询有界 | P1 |
| US-05 | 确认预览展示模式与执行内容，过期草稿有终态 | P1 |
| US-06 | 同刻大量到期任务快速公平受理与排队，跳过原因/诊断可查 | P1 |
| US-07 | 关键失败携带非密钥定位信息 | P2 |

### 2.3 功能方案

#### 2.3.1 功能清单

| 功能ID | 功能名称 | 优先级 | 来源 | 主要落点 |
|--------|---------|--------|------|---------|
| FEAT-01 | 定时 AGENTIC 池成员凭据版本口径修正 | P0 | US-01/US-07 | Console `resolve_service.py`；Worker `agentic/model.py`；API-09 诊断 data |
| FEAT-02 | 定时 AGENTIC 摘要模型快照完整且生效 | P0 | US-01 | Console `resolve_service.py`；Worker `agentic/run.py` |
| FEAT-03 | SKILL/REMINDER 准入依赖裁剪 + 快照最小身份 | P0 | US-02 | Console `resolve_service.py`；Contracts 文档/校验 |
| FEAT-04 | Schedule 数量配额确认边界复检 | P1 | US-02 | Worker `schedule_confirm.py`、`api/schedule_drafts.py` |
| FEAT-05 | CRON 严格 5 段校验与入口一致 | P1 | US-03 | Contracts `scheduling.py`；Worker `recurrence.py`；Runtime `schedule_authoring.py` |
| FEAT-06 | Misfire 计划槽计数与台账一致 | P1 | US-03 | Worker `recurrence.py`、`fire.py` |
| FEAT-07 | workday_only 与 misfire/日历不可用口径一致 | P1 | US-03 | Worker `recurrence.py`、`fire.py`、`scheduler/service.py` |
| FEAT-08 | Fire 准入校验投递渠道能力 | P1 | US-01 | Worker `schedule_admission.py`、`scheduler/service.py`、`schedule_lifecycle.py` |
| FEAT-09 | 跳过路径前置预检 | P2 | US-06 | Worker `scheduler/service.py`、`fire.py`、`schedule_quota.py` |
| FEAT-10 | 多副本去重准入与坏行隔离 | P1 | US-04 | Worker `task_schedule` 迁移、`scheduler/service.py`、`fire.py` |
| FEAT-11 | 维护故障不长期阻断后续 Fire | P1 | US-04 | Worker `worker/service.py`、`scheduler/service.py`、`worker/human_timeouts.py`、`muad_common.leader_election` |
| FEAT-12 | 确认预览展示模式与执行内容 | P1 | US-05 | Runtime `schedule_draft_events.py`、`config/api-messages.yaml`、Contracts `SchedulePreview` |
| FEAT-13 | Draft 过期状态与清理 | P2 | US-05 | Worker `schedule_drafts.py`、`schedule_retention.py`、Contracts/Console 设置 |
| FEAT-14 | 同刻大批到期调度吞吐与公平性 | P1 | US-06 | Worker `scheduler/service.py`、`scheduler/fire.py`、SharedSettings |
| FEAT-15 | 任务列表最近 Fire 查询有界 | P2 | US-04 | Worker `schedule_read.py`（LATERAL） |
| FEAT-16 | 定时任务诊断与可观测性 | P2 | US-07 | Worker `metrics.py`/日志、Console API-09 error data |
| FEAT-17 | Skill 输出边界失败与产物/终态口径修复（平台侧） | P1 | US-08 | `agent-core` sandbox/skill/outcome/failure、Runtime `skill_tools`/finalization/attachments、Worker `agentic_skills`/`skill_outputs`、Console `execution_export_view`、错误码/消息目录 |

### 2.4 范围与边界

| 类别 | 内容 |
|---|---|
| **范围（In Scope）** | FEAT-01~17；Contracts、Console 准入材料、Worker 调度/准入/执行/读取/保留、Runtime authoring 与确认预览、Agent Core Skill 输出边界/交付补救事实、Console 导出投影、迁移 0070（合并原 0071/0072）、Spec Delta、测试与性能门禁验证 |
| **非范围（Out of Scope）** | 提前批量生成 Fire/Execution；新增调度模式或改变 REMINDER/SKILL/AGENTIC 模式派生；改变 Worker 槽位数/副本数；改变 `WAITING_*` 阻断/占槽语义（保持现状并记录）；多租户轮转公平调度；调整平台配额默认值；前端页面改动；**具体 Skill 脚本（如 `incident-db-query`）自身的 stdout/文件输出行为由生产侧单独修复，不在本需求代码范围** |
| **前置假设** | 保持 Fire/Revision/Snapshot v4/Delivery 核心模型；不保留服务于旧实现的 `write_fire` 兼容分支，直接调用方/测试同步迁移；Console/Worker 可滚动部署并先执行迁移 |
| **有意妥协 / 技术债** | ① **不预生成**：9:00 批次在准入阶段按有界并发逐条创建，执行仍受进程槽位限制；② **OQ-03 保持立即 `SKIPPED(QUOTA)`**；③ **`WAITING_*` 保持阻断与占槽**；④ 不引入跨 Pod 租户公平轮转；⑤ 不主动扩缩容/不改配额默认值（运维项） |

### 2.5 验收条件

#### 2.5.1 业务规则与约束

| ID | 类型 | 描述 | 验证场景 |
|----|------|------|---------|
| RULE-01 | 业务规则 | 池成员冻结版本唯一来源是 `model_credential.revision`；与 API-09 校验同字段 | S-01、E-01 |
| RULE-02 | 业务规则 | 新任务准入时摘要模型配置非法必须拒绝；已受理任务恢复时摘要不可解析降级跳过（保留原上下文+warning+metric），不回退主模型；运行时摘要调用失败沿用既有降级 | S-01、E-02 |
| RULE-03 | 业务规则 | REMINDER/SKILL 不依赖模型 enabled/凭据，只冻结必要模型身份；AGENTIC 仍需完整模型/凭据/摘要 | S-02 |
| RULE-04 | 业务规则 | CREATE 确认必须在用户配额锁内复检 `max_schedules_per_user` | S-03 |
| RULE-05 | 系统约束 | CRON 只接受规范 5 段标准语法（禁用扩展/随机/别名），且必须存在可计算的下一次合法计划槽；所有入口同口径 | S-04 |
| RULE-06 | 系统约束 | 每个被消费的到期本地计划槽恰好归属一次：Fire 首槽 + 聚合 `missed_count` + DST gap；`occurrence_count` 增量 = Σ(Fire 首槽=1+missed_count) + DST gap 槽数；多槽计划按固定判定顺序原子写入（Fire **与 Execution** 非预期唯一键冲突均整计划回滚重读）；预检竞争在任何业务写入前零写入退出；`max_occurrences`/`until` 在枚举阶段截断 | S-05、B-01、E-06 |
| RULE-07 | 系统约束 | `workday_only` 仅作用于已到期槽（`utc <= now`），不提前消费未来槽；日历不可用 fail-closed 可见 | S-05、B-01 |
| RULE-08 | 系统约束 | Fire 准入校验 PUSH 路由通道出站能力 | S-06 |
| RULE-09 | 系统约束 | 同 occurrence 材料准入最多一次（正常无租约过期/崩溃）；坏 Revision（含 `current_revision_id IS NULL`）/非法 recurrence 不热循环并转可见状态 | E-03、E-04 |
| RULE-10 | 系统约束 | 维护循环 Redis 正常单 leader；Redis 不可用/局部网络分区启用 PG 协调降级，**跨维护周期保持执行权**，保证单位时间业务扫描次数有界（全 Redis 不可用 ≤1 执行者/周期；分区 ≤2 执行者/周期；查询量不随 N 副本线性放大）且禁止重复状态迁移；协调与业务扫描分别统计；行锁与 CAS 为正确性最终保障 | E-05、S-11 |
| RULE-11 | 业务规则 | 确认预览展示模式、执行内容、业务名称依赖、投递、预算；不暴露 UUID/内部工具标识 | S-08、B-02 |
| RULE-12 | 业务规则 | 过期 Draft 读面为 EXPIRED、确认报过期；终态 Draft 按保留清理；读面不新增独立 DB 往返 | S-09、S-11 |
| RULE-13 | 性能规则 | 正常 AGENTIC Fire 的 DB 总 IO（按成功 occurrence 归一化）较同负载基线不增加；跳过路径 0 次材料解析；多副本空轮询不线性放大；最近 Fire 扫描量与历史无关；同刻批量吞吐与计划触发到 Execution 创建完成的延迟不回归；性能门禁为完成硬条件 | S-07、S-10、S-11 |
| RULE-14 | 系统约束 | Skill stdout/stderr 超限（`SKILL_STDOUT_LIMIT`）、输出目录限额（`SANDBOX_OUTPUT_LIMIT`）与路径违规（`SKILL_OUTPUT_PATH_INVALID`）分离且准确进入错误码/诊断/提示；共享 Skill 层统一判定登记/补救资格：仅正常退出或输出流超限但可信完成事实证明进程自然完成（`exit_code=0`、未强制终止、结果契约通过）且完整性可验证时才可登记为正常交付物并作为补救证据；目录限额/路径违规始终优先拒绝登记部分产物与补救；强制终止/完整性未知仅诊断 | S-12、E-07、B-02 |
| RULE-15 | 业务规则 | 输出边界 CONTENT failure 后同一 Run 内 `deliver_artifact` 交付结果已确认且交付的不可变产物版本与失败调用产生、完整可补救的全部必需产物匹配时才解除 `failure_pending`（保留技术证据），成功终态不追加矛盾失败脚注；导出模型调用先统一投影分类，Run 汇总只含 `scope=RUN` 并保留 `POST_RUN` 明细与分类依据/限制，Task 保持自身口径；`failure_evidence` 由 Console 既有诊断/工具审计投影按稳定身份去重，成功 Run 不虚构 `decisive_failure` | S-12、E-07 |

#### 2.5.2 功能验收场景

| 场景ID | 设计影响 / 备注 |
|--------|----------------|
| S-01 | FEAT-01/02：版本分叉 + 摘要模型实际生效（真实 Console/Worker/模型探针） |
| S-02 | FEAT-03：模型禁用/凭据缺失下 SKILL 运行（真实服务与 DB） |
| S-03 | FEAT-04：批量/并发确认配额（真实 PG + API） |
| S-04 | FEAT-05：CRON 校验矩阵（含 6 段/别名/随机/无合法日期） |
| S-05 | FEAT-06/07：错过触发、工作日、日历不可用台账对账 |
| S-06 | FEAT-08：PUSH 通道失效在 Fire 准入被拒 |
| S-07 | FEAT-14/09/10：同刻大批到期吞吐、去重准入、跳过预检、预检竞争复用 claim |
| S-08 | FEAT-12：确认预览文本展示模式/内容/业务名称依赖/预算 |
| S-09 | FEAT-13：Draft 过期读/确认/清理/重放，读面单查询 |
| S-10 | FEAT-15：长历史下列表最近 Fire 查询与结果（LATERAL 扫描有界） |
| S-11 | 性能门禁硬条件：复用 runtime-pg-io-reduction 采集能力做同负载 A/B 与全部 11 项门禁证据（正常 IO/跳过/空轮询/分区/领取查询计划/批量端到端延迟/租约/预检竞争/多槽冲突/枚举截断/Draft 读取） |
| E-01 | FEAT-01：真实凭据轮换竞争的安全释放/显式失败 |
| E-02 | FEAT-02：摘要模型不可用准入显式失败、已受理旧快照降级跳过并可见 |
| E-03 | FEAT-10：坏 Revision（缺失/为空）/非法 recurrence 进入 NEEDS_ATTENTION 不热循环 |
| E-04 | FEAT-10：多副本同 occurrence 单次准入、单 Fire、单 Execution、租约过期接管、锁后租约复核 |
| E-05 | FEAT-11：Redis 不可用/局部网络分区降级 PG 协调、有界重复扫描、过期执行不阻断后续 Fire、连接释放安全 |
| E-06 | FEAT-09：跳过路径只写台账不调用 Console；竞争在任何业务写入前零写入退出并复用当前 claim 不丢不重复 |
| B-01 | FEAT-06/07：Misfire 边界槽、跨 DST gap/fold、ONCE 错过、`until`/`max_occurrences`、工作日仅到期槽 |
| B-02 | FEAT-16/17：诊断字段含非密钥定位、无密钥/敏感载荷泄漏；预览仅业务名称；stdout/输出目录错误诊断不含明文/正文 |
| S-12 | FEAT-17：Skill stdout/stderr 超限（含 exit_code=0 且进程自然完成、完整性可证明时登记；强制终止时仅诊断不登记）→ 准确错误码/诊断、失败提示具体可操作、`deliver_artifact` 仅交付本次失败调用完整产物且覆盖全部必需产物后解除 pending、成功终态无矛盾脚注、导出统一分类与失败证据一致 |
| E-07 | FEAT-17：输出目录限额/路径错误（含与 stdout 超限、exit_code=0、显式结果契约失败组合）时部分产物不登记与不可补救、目录安全判定优先、错误原因准确；Runtime 与 Worker 共用共享判定且结果一致 |
| S-13 | FEAT-01 独立发布验证（不依赖摘要模型）：周期 CRON 已有任务首次成功→更新模型 Key→下一次自然触发用新版本成功→修改池成员权重无错误冲突→真实轮换保护 |

完整人工步骤见 `scheduled-task-hardening.scenarios.md`。

#### 2.5.3 非功能指标与性能门禁

- **NFR-PERF-01**：跳过路径 0 次 Console 材料准入；最近 Fire 查询扫描/读取行数与历史量无关；同刻 K 条到期按有界并发准入；正常 AGENTIC Fire 数据库总 IO 不增加且较基线有实测下降；预检只做批次级只读查询，不在正常路径复制权威计数查询。
- **NFR-REL-01**：occurrence 幂等（唯一键+CAS+租约）；每 occurrence 至多一 Fire、至多一 Execution；多槽计划原子；不快照提前冻结，不改 Fire 时现准入语义。
- **NFR-SEC-01**：快照/预览/日志/指标/错误消息不出现密钥、凭据明文、Prompt 正文、向用户展示 UUID/内部工具标识。
- **NFR-COMPAT-01**：存量 Schedule/Revision/Fire/Execution 可读可继续执行；不要求用户重建；对外错误码/响应形状不变；Snapshot v4 历史行可解析。
- **NFR-TEST-01**：真实 PG（含并发/锁）集成测试 + 纯函数边界测试；浏览器场景按项目策略人工执行。

**性能门禁（任务完成硬条件；复用 `.code-flow/tasks/2026-12-16/runtime-pg-io-reduction/baseline/` 的采集/对比工具，不另建框架；历史基线数据不能直接替代本需求同负载 A/B 基线）**

分层执行（避免每个 TASK 重复整套压测）：

| 阶段 | 必须执行 | 是否阻塞后续 |
|---|---|---|
| TASK-001（实现前基线与关键 SQL 查询计划） | 采集当前版本同环境基线（相同数据规模/索引/配置/并发/预热）+ 关键 SQL `EXPLAIN (ANALYZE, BUFFERS)`（领取查询、最近 Fire、配额计数等） | **是** |
| 功能实现 TASK | 各项修复及对应 unit/integration、SQL 次数与关键并发测试 | **是** |
| 并发可靠性验证 | 多副本、租约、事务冲突、故障注入（含配额锁等待租约、错峰 tick） | **是** |
| 性能专项 TASK | S-11 完整 A/B、真实 EXPLAIN、吞吐及 P95/P99（Buffer/WAL/事务/DB 耗时全部实测） | **是** |
| 最终验收 | 真实模型、自然触发、更新 Key、完整证据核对与真实业务场景复验 | **是** |
| Archive | 遵循项目现有归档与 CI 策略 | — |

**功能优先级（三次评审要求）**：FEAT-01（凭据版本冻结错误）、FEAT-02（摘要模型完整快照及降级）、FEAT-03（移除 SKILL/REMINDER 无效模型依赖）放在最优先功能批次，且 **FEAT-01 必须独立可验证、可发布**，不等待全部调度优化完成才修复线上 `MODEL_CREDENTIAL_CHANGED`。TASK-002 独立发布边界使用场景 S-13（不依赖 TASK-003 摘要模型能力）；完整 S-01 摘要+凭据联合验收留到 TASK-018。

**基线与测试硬门禁**：TASK-001 的声明测试必须包含**真实基线完整性校验**（真实采集产物存在且可解析、三种负载有效样本、正常/跳过路径分开、PG 指标/EXPLAIN/环境与版本/源码版本及工作区摘要齐全、合成/空样本/缺失文件非零退出），不能仅靠采集器合成单测与人工复核；TASK-001 通过前不得修改生产代码。关键 DB 集成测试（TASK-010/011/016 等）运行时必须使用隔离 DB + 迁移并校验 executed/failed/skipped 数量；`DATABASE_URL` 缺失、缺表或任何**必测用例被 skip** 视为环境阻塞而非通过（阻塞任务完成），复用项目既有验收隔离机制，不修改全局 pytest 默认行为。

判定口径（必须写入 S-11 证据）：

- 以**成功处理的 occurrence** 为单位归一化数据库 IO；分别统计 SQL 次数、事务数、Buffer、WAL、数据库耗时。
- 正常执行与跳过路径分别对比，避免混合平均值掩盖回退。
- 分别覆盖单任务低负载、同用户集中到期、多用户集中到期。
- 对比必须相同数据规模、索引、配置、并发和预热条件。
- 同刻到期延迟从**计划触发时间**计到 **Execution 创建完成**（含排队等待），不能只统计 Admission HTTP 耗时。
- 现有 `runtime-pg-io-reduction` 基线工具只复用采集能力；历史数据不作为本需求通过依据。
- 性能门禁未通过/证据不足不得宣告完成。

| 验收项 | 通过要求 | 采集/对比方式 |
|---|---|---|
| 正常 AGENTIC Fire | 对比同负载基线，按成功 occurrence 归一化数据库总 IO 不增加且目标有实测下降；分别统计 SQL/事务/Buffer/WAL/DB 耗时 | 复用 `baseline/collect_*`/采集能力 + 同环境 A/B；覆盖低负载/同用户集中/多用户集中 |
| QUOTA/OVERLAP 跳过 | 稳定拒绝场景材料解析调用为零；与正常路径分别统计 SQL/事务/DB 耗时 | Console 材料接口调用计数 + 日志/指标 |
| 多副本空轮询 | 数据库查询量不随副本数量线性放大；局部网络分区至多 Redis leader + PG 降级各一执行者 | 复用 `collect_idle_multi_replica_scenario.py` 思路，1 vs N 副本 + 分区模拟 |
| 最近 Fire 查询 | 固定分页大小，历史增长后扫描行数与 Buffer 读取保持有界 | `EXPLAIN (ANALYZE, BUFFERS)` 对比历史增长前后 |
| 同刻批量到期 | 吞吐不下降，P95/P99 与“计划触发到 Execution 创建完成”的端到端等待不回退 | 受控批 K 同刻到期 + 分位数指标（含排队） |
| 租约超时 | 旧持有者不得提交过期结果；锁等待后用新语句复核租约 | 故障注入（阻塞/杀持有副本）集成测试 |
| 预检竞争 | 不热循环、不丢失、不重复执行、零业务写入退出 | 预检与写事务间状态翻转测试 |
| 多槽冲突 | Fire/Execution 任一非预期唯一键冲突整计划回滚，不跳过尚未处理的合法槽 | 预置 Fire/Execution 冲突/并发集成测试 |
| max_occurrences | 任何聚合场景均不得超消费 | 纯函数 + 集成边界测试 |
| Draft 读取 | 不新增独立数据库往返 | SQL 计数/测试断言单查询 |
| 领取查询计划（R2-03） | 大量未来 Schedule + 少量到期 + 零/极少量坏 Revision 时空轮询/领取的扫描行数、Buffer、耗时有界 | S-11 独立场景 + EXPLAIN；不提前加索引 |

#### 2.5.4 验证环境假设

| 维度 | 假设 | 验证方式 / 参数 | 不满足时 |
|------|------|----------------|---------|
| 容量 | 并发确认/多副本准入/100~1000 同刻到期等测试规模按任务声明，精确吞吐待压测 | 集成测试 + 复用基线脚本 + 可选压测 | 记录缺失与 owner |
| 硬件 | 本地/CI 真实 PostgreSQL，Worker 可起 ≥2 进程/实例模拟多副本；Redis 可用（leader 故障用注入） | docker/compose 或项目测试环境约定 | 记录未覆盖场景与 owner |
| 依赖 | Console/Worker/Runtime 内部 HTTP 真实边界；模型/摘要模型用可控探针 provider 或测试模型 | 测试 fixture / e2e 场景 | 记录缺失与 owner |
| 测试预算 | unit + integration 为主；性能门禁按任务声明；人工场景按 `scenarios.md` | 任务文档声明测试 | 记录未覆盖风险与 owner |

---

## 3. 技术设计

### 3.1 现状与边界

| 维度 | 内容（证据） |
|------|----------------|
| **受影响入口与调用链** | ① Console 准入材料：`ScheduleResolveService._model_materials` / `_summary_model`（`apps/console-platform/backend/src/muad_console_platform/application/resolve_service.py:347-421`）→ Worker `ScheduleAdmissionService` → Snapshot v4。② 调度：`SchedulerLoop.run_fire_forever/run_due/_process/_claim_due_schedule`（`apps/agent-worker/src/muad_agent_worker/scheduler/service.py:183-470`）→ `write_fire`（`scheduler/fire.py:119-520`）→ `recurrence.plan_occurrence`（`scheduler/recurrence.py:243-330`）。③ 确认：`ScheduleConfirmService.confirm/_create/_update`（`application/schedule_confirm.py:240-518`），Draft 预检 `schedule_drafts.py:529-650`、`879-984`。④ 生命周期恢复：`ScheduleService._admit/resume`（`schedule_lifecycle.py:484-640`）。⑤ Worker 循环：`WorkerLoop.run_maintenance_forever/reclaim_expired`（`worker/service.py:478-505,969-1045`）、`DeadlineSweeper`（`scheduler/service.py:83-140`）、`HumanTimeoutLoop`（`worker/human_timeouts.py:206-250`）、`LeaderLease`（`packages/common/src/muad_common/leader_election.py`）。⑥ 读取：`ScheduleReadService._last_fires/list_page/fire_history`（`application/schedule_read.py:321-611`）。⑦ 保留：`ScheduleRetentionService/Loop`（`application/schedule_retention.py:256-560`）。⑧ 预览：`render_schedule_draft_preview`（`apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py:152-172`）。⑨ 凭据解析：`resolve_runtime_credentials/_frozen_selection`（`runtime_credentials.py:110-127`）、Worker `CapacityModelPool._resolve`/`frozen_members`（`application/agentic/model.py:89-103,157-220`）。⑩ 压缩/摘要：`agentic/run.py:_compactor`（`:624-636`）、`agentic/compaction.py:TaskContextCompactor`。 |
| **受影响调用方、契约与测试** | Contracts：`Recurrence`、`ScheduleModelMaterials`、`SnapshotModel`、`SchedulePreview`、`PlatformSettings.ScheduleSettings`、`AdmissionRequest`。已有测试：`tests/agent_worker/test_scheduled_v2_*.py`、`test_scheduler_*.py`、`tests/console_internal/test_scheduled_v2_*`、`tests/agent_runtime/test_schedule_authoring_compiler.py`、`tests/contracts/test_scheduled_v2_settings.py`、`test_scheduled_v2_contracts.py`、`tests/agent_worker/test_scheduled_v2_retention.py`、`tests/architecture/test_scheduled_v2_lifecycle_wiring.py`。`write_fire` 直接调用方（`SchedulerLoop`、相关测试/fixture）需随新 plan 同步迁移，**不保留旧兼容分支**。 |
| **可复用的既有机制与惯例** | PG `FOR UPDATE SKIP LOCKED` 行锁与 CAS；`task_submission` 幂等；`advisory_xact_lock` 用户配额锁（`schedule_quota.py:109-120`）；`delivery_capability_error`（`schedule_admission.py:207-217`）；`write_fire` 单事务写 Fire/Execution/事件；`ScheduleRetentionService` 有界游标批删；Runtime `activity_messages` 消息目录；`muad_common.leader_election.LeaderLease`（无 PG 降级，需要扩展）；`record_outcome/record_gauge` 指标目录；Runtime 延迟桶模式 `record_latency`（`apps/agent-runtime/src/muad_agent_runtime/metrics.py:672`）；runtime-pg-io-reduction 基线采集脚本与 perf gate。 |
| **明确不改的部分** | 模式派生规则（`PAYLOAD_MODE`）；Fire/Execution 核心身份（`(tenant,schedule,scheduled_at)` 唯一、`schedule:{id}:{scheduled_at}` 幂等键）；Snapshot v4 的 mode 形状与 hash 算法（除新增校验）；Delivery/Outbox 投递协议；Worker claim 槽位与 `WAITING_*` 占用语义；前端 Confirm 交互；调度器不改提前生成。 |
| **约束与未知项** | 适用 Spec 见 Spec Compliance Matrix。未知：生产 Console resolve 延迟分布与索引实际计划需用基线/EXPLAIN 验证；`schedule_draft` 存量规模与清理批次量需确认；既有 `schedule_fire` 唯一索引反向扫描的实际计划（文件 `uq_schedule_fire_occurrence (tenant_id,schedule_id,scheduled_at)` 可支撑，仍以 EXPLAIN 验证）。 |

### 3.2 方案选型

#### 备选方案对比

| 对比维度 | 权重 | 方案A（本设计：Fire 时现准入 + 有界并行/租约/批量预检/PG 降级） | 得分 | 方案B（提前批量生成 Fire/Execution） | 得分 |
|---------|------|------------------------------------------------------------------|------|--------------------------------------|------|
| 功能完备性 | 30% | 保留快照新鲜度/权限在下次 Fire 生效/配额语义；修复全部缺陷 | 9 | 无法保证快照新鲜度，需重定义配额/取消/期限 | 5 |
| 性能预期 | 25% | 有界并行 + 去重 + 批次只读预检；正常路径 DB IO 不翻倍 | 9 | 提前物化瞬间可领取，但执行仍受槽位 | 7 |
| 实现复杂度 | 20% | 中等：租约列、并行准入、统一 plan 模型、PG 降级 helper、迁移 1 个 | 7 | 高：提前量/horizon、清理、配额/期限改写 | 4 |
| 维护成本 | 15% | 沿用现有锁序/幂等/CAS/leader 机制 | 8 | 引入预生成状态机与清理面 | 4 |
| 风险评估 | 10% | 回滚/兼容可控，风险点在并发/口径，有性能门禁 | 8 | 语义风险高 | 4 |
| **最终得分** | **100%** | | **8.45** | | **4.95** |

#### 关键决策记录

| 决策点 | 选择 | 被否决项 | 理由 | 可逆性 |
|---|---|---|---|---|
| 凭据版本字段 | 保留 `pool_members[].revision` 名称，来源改为 `model_credential.revision`，契约文档明确语义 | 改名为 `credential_revision` + Snapshot 版本升级 | 避免老快照兼容层与 hash 漂移；缺陷是取值来源而非字段名 | 易 |
| 摘要模型失败分层 | 新任务准入非法配置 → 永久拒绝；已受理恢复时摘要目标不可解析 → 保留原上下文跳过摘要 + warning + metric（不回退主模型）；运行期摘要调用失败复用既有降级 | Worker 对坏旧快照抛 `SCHEMA_INCOMPATIBLE` 终止任务；静默跳过 | 上下文压缩是可选优化，必须遵守“压缩失败不拖垮 Run/Task”原则；新任务配置错误仍显式拒绝 | 易 |
| 无模型模式快照 | 保留 `SnapshotModel` 必填；SKILL/REMINDER 只冻结身份（单行 ModelDefinition 读取），**不查成员池/凭据版本/摘要** | `model` 可空/新 schema；冻结完整 pool | 不改 Snapshot v4 形状与历史解析；删除无消费方查询 | 中 |
| 多槽计划与写入 | 统一 `OccurrencePlan.entries` 槽分区模型；固定事务判定顺序（锁定/锁后复核栅栏→权威配额/重叠→需重准入则零写入退出→写全部 Fire/Execution/Event→一次更新计数指针清 lease）；Fire **与 Execution** 非预期唯一键冲突均整计划回滚重读；`max_occurrences`/`until` 枚举阶段截断；删除旧 `write_fire` 兼容分支 | 单 Fire 冲突后 `count_slots=False` 推进指针；Execution 冲突静默返回已有 ID；逐 Fire 部分写入 | 防聚合计划部分冲突跳过合法槽；防静默关联未验证历史 Execution；预检竞争不得已提交 MISFIRE | 中 |
| 调度时间 vs 租约时间 | occurrence 计算用 drain 固定 `moment`；租约领取/过期/写复核用 PG 当前时间；**获得行锁后用新的 SQL 语句**（如 `database_now`）复核 `lease_until` | 租约复用 `moment`；锁查询语句的 `statement_timestamp()` 直接判断 | `statement_timestamp()` 是语句起点；锁等待后需新语句取锁后时间 | 易 |
| 写事务栅栏 | 锁后在**新语句**校验：`status=ACTIVE AND is_deleted=false AND current_revision_id=:revision_id AND next_fire_at=:original_pointer AND fire_lease_owner=:token AND fire_lease_until>PG_now`（`:original_pointer` 为领取时原始扫描指针，`PG_now` 为锁后新语句时间） | 仅校验 revision/next_fire_at；绑定聚合后槽；用锁前时间 | 保证旧持有者/过期租约无法提交过期结果 | 易 |
| 预检竞争 | 事务固定顺序中权威判定在**任何业务写入之前**；预检拒绝但锁内权威复核允许 → 零业务写入退出并保留当前 claim/lease，锁外正式准入后同 token 再写事务；不释放 lease、不引入 `seen NOT IN` | 释放 lease 等下一轮（同 drain 热循环）；先写 MISFIRE 再发现允许 | 不丢 occurrence、不重复领取、无部分写入 | 易 |
| 配额预检与统计复用 | 预检与权威 `admit_fire` **共享 `schedule_quota.py` 统计定义**（有效 Fire 状态集合、AGENTIC 条件、非终态集合、租户/用户过滤、本地日窗口、拒绝原因/阈值）；预检批次级只读不取 advisory，按分组一次性聚合（不按用户相关子查询 N 次）；评估权威查询将每日总 Fire+每日 Agentic Fire 合并为一次条件聚合（以 EXPLAIN/A-B 为准，不优则保留） | 每条 occurrence 重复执行 admit_fire；两套统计逻辑 | 避免正常路径按 occurrence 翻倍 DB 查询且规则漂移 | 易 |
| 多副本准入去重与领取量 | `task_schedule.fire_lease_owner/fire_lease_until` 单条 `UPDATE ... FROM (SELECT ... FOR UPDATE SKIP LOCKED LIMIT k) RETURNING` 领取；**claim_size = min(scheduler_batch_size, scheduler_admission_concurrency)**，无 *2；动态补充只领空闲许可数；租约预算覆盖 Revision/设置/预检/准入/写事务等待全流程，不自动续租 | 领取 concurrency*2 导致排队耗租约；自动续租 | 避免排队任务租约临近过期造成重复准入/丢弃；实现简单 | 易 |
| 最近 Fire 查询 | 分页 Schedule 集合 `LEFT JOIN LATERAL (... ORDER BY scheduled_at DESC LIMIT 1)`；复用唯一索引 `uq_schedule_fire_occurrence` 反向扫描，验证后必要才加索引 | `DISTINCT ON` + 新 Fire 索引 | 保证每 Schedule 单次索引查找，扫描量有界；避免无必要索引写放大 | 易 |
| 维护循环故障降级 | 目标为**同时限并发与限单位时间扫描次数**：Redis 正常单 leader；Redis 不可用时获胜者通过 PG session advisory lock **跨维护周期保持执行权**（不在每 tick 释放重抢），Redis 恢复或退出时释放；全局至多 Redis leader + PG fallback 各一（≤2 执行者）；行锁/CAS 保证不重复状态迁移；专用连接（不挤占业务池）显式释放/失效 | 全副本每轮运行；每 tick 抢/放 lock（错峰 tick 可导致每周期多次扫描）；严格跨 Redis/PG 选主 | 错峰 tick 下 tick-scoped lock 不能限制周期扫描次数；跨周期持有单连接既有界又不复杂化 | 易 |
| 维护循环租约与连接 | `LeaderLease` 暴露失败原因；新增 `leader_or_pg_fallback` helper：获胜者跨维护周期持有 session advisory lock，每周期探测 Redis 恢复则释放回 Redis leader；专用连接来自独立连接预算（不与业务共享池长期挤占）；解锁失败/取消时 invalidate；**分别统计协调查询与业务扫描** | 改每个循环各自实现；session lock 随连接回池 | 保证扫描频率有界且连接安全；指标可区分协调与业务 IO | 易 |
| CRON 校验 | Contracts 共享校验器：5 段词法白名单（仅数字/`*`/`,`/`-`/`/`）+ 拒绝 `@`/字母扩展（`R/H/L/#` 等）+ croniter 可计算下一槽 | 只调 `croniter(cron)`；仅 `split()==5` | 阻止随机/无合法日期/别名；单一口径 | 易 |
| Draft 过期设置 | 新增 `PlatformSettings.schedule.max_draft_history_days` | 复用 fire/execution 保留天数 | 语义独立，设置体系统一 | 中 |
| 大突发并发 | 新增 `SharedSettings.scheduler_admission_concurrency` 有界并行 + `scheduler_fire_lease_sec`；租约预算覆盖全流程（含锁等待余量）；claim_size=min(batch, admission_concurrency) | 无限并发 / 单线程 / 超领 | 控制 Console/DB 压力并避免租约抖动 | 易 |
| 性能验证 | 复用 runtime-pg-io-reduction 采集工具并增加 11 项硬门禁；分层执行（实现前基线/各 TASK 局部/性能专项 S-11/最终验收）；历史基线不替代同负载 A/B | 新建性能框架 | 工具已有、口径一致；门禁为完成硬条件 | 易 |
| Skill 输出超限语义 | 拆分 `SKILL_STDOUT_LIMIT`（stdout/stderr 流超限）与 `SANDBOX_OUTPUT_LIMIT`（输出目录文件限额）；`skill_result_outcome` 按 output_notice 输出准确 error_code；错误码/消息/失败提示目录登记 | 继续共用 `SANDBOX_OUTPUT_LIMIT` 并折叠为 `SKILL_EXECUTION_FAILED` | 两种边界处置完全不同（目录限额不可登记部分产物、stdout 限额目录完好仍可登记）；诊断必须可归因 | 易 |
| stdout 超限后的产物登记 | stdout 超限但 `collect_outputs_async` 成功时仍登记 `OUTPUT`（Runtime/Worker 一致）；只有输出目录限额/路径错误才不登记部分产物 | 因 output_notice != None 一律跳过登记 | 合法产物已完整落盘，跳过登记会让用户只能靠模型自行 workspace shell+deliver_artifact 补救 | 中 |
| 输出边界失败后的 pending 解除 | 同一 Run 中 pending failure 为 `SKILL_STDOUT_LIMIT`/`SANDBOX_OUTPUT_LIMIT` 的 content failure 且后续 `deliver_artifact` 成功 → 解除 `failure_pending`（保留 last_failure/unverified write 技术证据） | 保持 pending 并在成功终态追加“技能执行失败”脚注；泛化忽略所有失败 | 用户在产物成功交付后不应看到矛盾失败说明；保留证据不影响排查；只限输出边界 content failure，不弱化未验证写/安全 gate | 中 |
| 导出 Run 模型统计 | `model_calls` 标注/区分 run 内与 run 结束后的后置模型调用；`summary.model_call_count`/`total_model_latency_ms` 只计 Run 执行期内调用（以 execution 结束时间边界）；`failure_evidence` 在无 finalization 时由已确认工具失败补齐 | 全部模型审计行直接求和 | 避免 Run 统计混入记忆整理等后置调用；成功 Run 的失败候选与 failure_evidence 一致 | 易 |
| 失败提示与诊断 | 新增 `failure.SKILL_STDOUT_LIMIT`/`failure.SANDBOX_OUTPUT_LIMIT` 消息目录词条与 `failures.py` 映射；错误码 `SKILL_STDOUT_LIMIT` 进入 api-kit/error catalog/契约测试；`tool_call_audit`/导出诊断带 `output_notice` | 继续复用泛化 `SKILL_EXECUTION_FAILED` 提示 | 用户和运维需知道“输出超限”与下一步（写文件而非 stdout），而不是联系管理员查运行记录 | 易 |

#### 技术栈

沿用项目现有：Python 3.12 / FastAPI / SQLAlchemy Async / PostgreSQL / Redis / Pydantic contracts / croniter（提升为 contracts 依赖）。无新增运行时服务。

### 3.3 架构设计

```mermaid
graph TB
    subgraph "Console Platform"
        C1["ScheduleResolveService<br/>_model_materials / _summary_model"]
        C2["API-09 Resolve Runtime Credentials<br/>409 data 诊断"]
    end
    subgraph "Agent Worker"
        S1["SchedulerLoop (每副本)<br/>单SQL租约领取 + 有界并行准入"]
        S2["recurrence.plan_occurrence<br/>统一 entries 槽分区"]
        S3["write_fire 原子事务<br/>全计划写入/冲突回滚"]
        S4["Maintenance loops<br/>Redis leader / PG fallback"]
        S5["Read/Retention<br/>LATERAL 最近 Fire / Draft expire+clean"]
        Q1["ScheduleConfirmService<br/>CREATE 配额复检"]
    end
    subgraph "Agent Runtime"
        T1["schedule_authoring / task_tools<br/>Draft + 预览"]
    end
    subgraph "Data"
        DB[("task.task_schedule / revision / draft / fire / execution")]
    end
    C1 --> S1
    C2 --> S1
    S1 --> S2
    S1 --> S3
    S3 --> DB
    Q1 --> DB
    T1 --> S1
    S4 --> DB
    S5 --> DB
```

### 3.4 模型与不变量

**核心对象与唯一事实源**

| 对象 | 唯一事实源 | 所有权 / 读写方 |
|---|---|---|
| Schedule 配置 | `task.task_schedule_revision`（不可变） | Worker 确认/更新写；调度/Fire 读 |
| Schedule 生命周期与扫描指针 | `task.task_schedule`（含新增 fire_lease_*） | Worker 生命周期/调度写；读取面读 |
| occurrence 台账 | `task.schedule_fire` 唯一 `(tenant_id, schedule_id, scheduled_at)` | 调度事务写；读取面读 |
| 执行 | `task.task_execution`（冻结 Snapshot v4） | 调度创建；Worker 执行；终态 CAS |
| 凭据版本 | `control.model_credential.revision` | Console 管理写；Console 准入材料/API-09 读；Worker 冻结引用 |
| 用户配额 | Advisory lock `(tenant,owner)` + DB 当前行计数（仅权威写事务） | 确认/调度写事务内判定 |
| 调度准入租约 | `task.task_schedule.fire_lease_owner/fire_lease_until` | 调度 claim/write 事务写；其他副本过滤读取 |
| 维护执行权 | Redis `muad:leader:*`（正常）→ PG session advisory lock（Redis 不可用降级） | 维护循环每 tick 获取 |
| Draft | `task.task_schedule_draft` | Draft/Confirm API 写；保留循环清理 |

**状态迁移**

| 当前状态 | 触发 | 目标状态 | 守卫条件 |
|---|---|---|---|
| `PENDING` Draft | `expires_at <= now`（读面派生 / 保留循环落库） | `EXPIRED` | 仅 PENDING；幂等重放不受影响 |
| `PENDING` Draft | 用户 confirm/reject | `CONFIRMED`/`REJECTED` | draft_hash、未过期、确认 ref 唯一 |
| `ACTIVE` Schedule | 坏 Revision（缺失/为空）或非法 recurrence 检测 | `NEEDS_ATTENTION` | 持 Schedule 行锁 + lease token；写 SCHEDULE 事件，`next_fire_at=NULL` |
| `ACTIVE` Schedule | Fire claim | 无状态变化，设置 lease | `status=ACTIVE AND is_deleted=false AND (current_revision_id IS NULL OR (next_fire_at IS NOT NULL AND next_fire_at <= :moment)) AND (fire_lease_until IS NULL OR fire_lease_until < statement_timestamp())` |
| `ACTIVE` Schedule | Fire 写事务成功/失败/跳过 | 保持 ACTIVE 推进 `next_fire_at` 或 `ENDED(EXHAUSTED/COMPLETED)` | 行锁内（新语句）复核 status/revision/原 `next_fire_at`/lease owner/lease 未过期；清除 lease |
| `ACTIVE` Schedule | pause/cancel/update affecting/resume | PAUSED/CANCELLED/ACTIVE | 持有 Schedule 行锁；清除 fire_lease_*；使旧 claim 失效 |
| `ACTIVE` Schedule | Fire **或 Execution** 非预期唯一键冲突 | 回滚整计划事务；重读权威状态 | 重读并确认原指针、Revision、状态及有效租约**仍全部匹配**才标记 `NEEDS_ATTENTION(FIRE_CONFLICT)`；否则按权威变化视为 superseded（不静默关联未验证已有 Execution） |

**不变量**

| 不变量ID | 约束 | 违反时的行为 / 处理 | 验证方式 |
|---|---|---|---|
| INV-01 | 定时快照冻结的池成员版本 = 凭据版本；与 API-09 同字段 | 不写畸形快照；回归测试断言版本不同场景 | 单元/集成（E-01） |
| INV-02 | AGENTIC 若配置摘要模型，准入要求可解析完整定义；已受理任务恢复时摘要不可解析只降级跳过（原上下文+warning+metric），不终止/不回退主模型；运行期摘要失败沿用既有降级 | 新任务准入返回永久错误不建 Execution；旧快照执行继续并留可见降级 | 集成（S-01/E-02） |
| INV-03 | SKILL/REMINDER 准入不依赖模型 enabled/凭据/成员池/摘要；快照只含模型身份 | 准入通过；不查询 pool_members/credential | 集成（S-02） |
| INV-04 | 用户非终态 Schedule 数 ≤ 配额 | 确认拒绝 `SCHEDULE_QUOTA_EXCEEDED`，无半条写入 | 并发集成（S-03） |
| INV-05 | CRON 严格 5 段标准语法且存在可计算下一槽 | 契约校验失败，所有入口一致；随机/别名/无日期拒绝 | 契约/纯函数（S-04） |
| INV-06 | 多槽计划固定事务判定顺序：锁 Schedule→新语句锁后栅栏→权威配额/重叠判定（任何业务写入前）→需重新准入则零业务写入退出并保留 claim→统一写全部 Fire/Execution/Event→一次更新计数指针清 lease；Fire **与 Execution** 任一非预期唯一键冲突整计划回滚重读，不部分推进指针，禁止静默关联未验证历史 Execution | 冲突不跳过合法槽；重读后仅当原指针/Revision/状态/有效租约仍匹配才标 FIRE_CONFLICT，否则 superseded | 集成/并发（S-05/B-01/E-06） |
| INV-07 | 每个到期本地计划槽恰好归属一次：`occurrence_count 增量 = Σ(Fire 首槽数 1 + missed_count) + DST gap 槽数`；DST gap 不计入 missed_count | 纯函数断言失败即拒绝；不静默丢槽 | 纯函数/集成（S-05/B-01） |
| INV-08 | `max_occurrences`/`until` 在槽枚举阶段截断；未来槽不参与工作日判定/计数 | 枚举器到达边界即停止并设置结束原因；不超消费 | 纯函数（B-01） |
| INV-09 | `workday_only` 仅作用于已到期槽；非工作日/日历不可用不执行且原因可见 | 聚合为对应跳过 Fire；fail-closed | 集成（S-05） |
| INV-10 | PUSH Fire 冻结路由失效/通道不支持，不建 Execution | 永久准入失败落 Fire/attention | 集成（S-06） |
| INV-11 | 租约领取/过期/写复核使用 PG 当前时间；获取 Schedule 行锁后必须用**新的 SQL 语句**取得锁后 PG 时间并复核全部栅栏（status/revision/原 next_fire_at/token/`lease_until > PG_now`）才可写入；旧/过期持有者不得写 | 锁后栅栏不满足即零写入退出并留指标；清理 lease | 并发/故障测试（E-04） |
| INV-12 | 同 occurrence 材料准入至多一次（正常无租约过期/崩溃）；claim_size=min(batch, admission_concurrency)，租约预算覆盖全流程、不自动续租；预检竞争复用当前 claim 不热循环 | lease 过滤 + 写 token 栅栏；竞争路径零业务写入并保留 lease 直到正式写入完成 | 多副本集成（E-04/E-06/S-11） |
| INV-13 | 坏 Schedule（含 `current_revision_id IS NULL`）被领取处理并转 NEEDS_ATTENTION；不热循环 | 行锁内状态迁移；领取查询计划经验证有界 | 集成（E-03/S-11） |
| INV-14 | occurrence 唯一（Fire 唯一键 + Execution 幂等键 + CAS）；永不重复执行；Execution 冲突不静默复用现有 ID | 事务内任何 Fire/Execution 插入冲突整体回滚重读 | 集成/并发测试 |
| INV-15 | 正常路径 DB IO（按成功 occurrence 归一化，SQL/事务/Buffer/WAL/DB 时间分列）不高于同负载基线；预检与权威 `admit_fire` 共享统计定义；预检批次只读不取 advisory；权威查询合并评估以 EXPLAIN/A-B 为准 | 性能门禁未过/证据不足不进入验收 | S-11 |
| INV-18 | 维护循环故障期允许**有界重复扫描**且单位时间扫描次数有界：PG 降级执行权跨维护周期保持（Redis 恢复/退出释放），全 Redis 不可用 ≤1 执行者/周期、局部分区 ≤2 执行者/周期；行锁/CAS 保证不重复状态迁移；advisory lock 专用连接不返回池时带锁、不长期挤占业务池 | 解锁失败/取消即 invalidate 连接；协调与业务扫描指标分开统计；错峰 tick 不放大扫描次数 | E-05/S-11 |
| INV-19 | 所有可能阻塞的锁（Schedule 行锁 + `pg_advisory_xact_lock` 用户配额锁 + 其他行锁）获取完成后、首次业务写入前必须完成最终租约有效性复核（合并进已有 SQL 取 PG 当前时间，避免额外往返）；过期则零写入退出 | 不引入续租；写事务全栅栏；配额锁等待超租约必须拒绝 | E-04 |
| INV-16 | 过期 Draft 不呈现 PENDING；读面单查询；终态 Draft 有界清理；幂等重放不变 | 读面 SQL 派生状态；保留循环批处理 | 集成（S-09） |
| INV-17 | 诊断字段不含秘密，label 基数有界；预览仅业务名称 | 代码评审+泄露测试；日志/指标字段白名单 | 契约测试（B-02） |
| INV-20 | stdout/stderr 流超限与输出目录限额/路径违规使用不同通知/错误码（`SKILL_STDOUT_LIMIT` vs `SANDBOX_OUTPUT_LIMIT` vs `SKILL_OUTPUT_PATH_INVALID`），且 Skill 失败的工具结果/审计/导出显示准确 `error_code`/`error_message`/`diagnostic`，不折叠为泛化 `SKILL_EXECUTION_FAILED`；多通知并存时目录安全/路径 > 目录限额 > 流超限，`output_truncated`/截断诱发的 `result_error_code` 不掩盖真实超限原因 | 缺 error_code 时按 output_notice 明确映射；不丢失 output_truncated；`exit_code=0` 与失败原因可同时解释；显式结果契约失败保留契约原因并不可补救 | 单元/集成（S-12/E-07/B-02） |
| INV-21 | 产物登记/补救资格由共享 Skill 层纯判定（Runtime/Worker 复用），结果契约校验明确三态：`PASSED`（已明确验证通过）、`FAILED`（已明确验证失败）、`UNVERIFIED_DUE_TO_TRUNCATION`（因输出截断无法完成校验；主错误可归因 `SKILL_STDOUT_LIMIT`，但不得凭“未发现其他错误”认定契约通过，按既有契约保守处理为不可登记/不可补救）。仅正常退出或输出流超限但可信完成事实证明进程自然完成（`exit_code=0`、未被宿主强制终止）、无目录限额/路径错误、完整性可验证且契约状态为 `PASSED`（或 Skill 无显式契约）时登记为 `OUTPUT`（返回 artifact_id）并可作为补救证据；进程被强制终止/完整性未知仅保留扫描结果作诊断，不登记、不可补救；输出目录限额/路径错误始终优先拒绝部分输出登记与补救（即使 status=SUCCEEDED 或同时有 stdout 超限） | 拒绝时失败输出登记日志/指标可见；不解析业务文件猜测完整性；组合故障测试覆盖 | 单元/集成（S-12/E-07） |
| INV-22 | 完整补救成立 = 产物完整性可证明 AND 必需产物集合非空 AND 全部必需产物登记成功（任一登记失败则记所需产物数/失败诊断，不得缩小必需集合） AND 全部对应不可变版本已确认交付。`failure_pending` 为输出边界 CONTENT failure 时，仅当 `deliver_artifact` 交付结果已确认、交付不可变版本与失败调用产生的全部必需产物逐一匹配（artifact_id+版本/校验和）且集合去重后覆盖全部必需产物（同一产物重复交付不增加已完成数量）才解除（仅清 pending，保留 last_failure/unverified-write/blocked attempts 技术证据）；输出边界失败的新关联判定优先，不能被另一次同工具无关 execute 成功绕过；部分交付、登记失败、同 Run 其他产物、历史产物、同路径覆盖版本、未确认交付、普通 Skill 执行失败均不解除；强制终止留下的不完整文件不得通过 workspace 路径重新登记绕过共享资格判定；FailureState/失败证据的产物引用与已确认交付集合必须随现有序列化、Checkpoint 与事件重放恢复（新失败替换旧失败不继承旧补救集合；缺少关联证据保守保留 pending）；其他失败/gate 规则不变；成功终态不追加矛盾失败脚注 | 不满足条件保持 pending 并正常披露；不静默清除安全 gate/未验证写；恢复链路保留集合 | 单元/集成（S-12） |
| INV-23 | 导出一次模型调用投影分类并让所有汇总共用：Run 的 `model_call_count`/`total_model_latency_ms`/模型重试 `retry_count`/`slowest_steps` 模型调用/模型 Token 汇总只含 `scope=RUN`，`model_calls` 保留全部明细与 scope/依据。`BACKGROUND` 只表示模型池资源调度类别，不能单独归为 `POST_RUN`（Run 内摘要压缩也是 BACKGROUND）；分类顺序：① 明确的记忆整理调用归属 → `POST_RUN`；② 明确的主模型/Run 内摘要调用归属 → `RUN`；③ 缺少业务归属时以 `create_time > end_time` 辅助（Run 已结束且有完整时间）；④ 缺时间或 Run 未结束 → `DEFAULT_RUN_UNKNOWN` 计入 `RUN`，不误判后置；⑤ Task 保持自身执行口径。导出说明依据与限制；Run 成功且有 confirmed/remediated tool failure 时 `failure_evidence` 由 Console 既有诊断/工具审计投影按 tool_call_id 去重补齐，与 `diagnosis`/`failures.csv` 一致且 `decisive_failure` 不伪造 | 缺数据/未结束保持降级可见；不新增逐行查询或 Console→Runtime 应用层依赖；不新增数据库字段 | 集成（S-12/B-02） |

### 3.5 数据设计

**迁移 `0070_runtime_pg_io_control_schema.py`（合并原 0071/0072，down_revision = `0069`）**

**新增表**：无新表。

**修改表 `task.task_schedule`（新增列）**

| 字段名 | 类型 | 可空 | 默认值 | 索引 | 说明 |
|---|---|---|---|---|---|
| fire_lease_owner | `varchar(128)` | Y | NULL | 复用 `ix_task_schedule_due` | 当前领取批次令牌 `instance:batch_uuid` |
| fire_lease_until | `timestamptz` | Y | NULL | 同上（过滤谓词） | 租约到期（以 PG 时钟写入/校验） |

**索引策略（R-05/R-13 修订）**

| 索引 | 处理 | 理由 |
|---|---|---|
| `ix_task_schedule_due`（已有） | 复用，不改 | 到期扫描按 `(status,next_fire_at)` 部分索引；lease 过滤作为回表谓词（partial 谓词不能含 `now()`） |
| `uq_schedule_fire_occurrence (tenant_id,schedule_id,scheduled_at)`（已有唯一约束索引） | **复用**；必要时反向扫描 | 最近 Fire 用 `LEFT JOIN LATERAL (... WHERE tenant_id=:t AND schedule_id=s.id AND is_deleted=false ORDER BY scheduled_at DESC, id DESC LIMIT 1)`，每 Schedule 单次索引查找；先以 `EXPLAIN (ANALYZE, BUFFERS)` 验证，若现有唯一索引无法支持再评估新增，默认**不新增 Fire 索引** |
| `ix_task_schedule_draft_owner_status (tenant_id,owner_user_id,status,expires_at)`（已有） | 复用/验证 | Draft 清理/过期扫描先验证现有索引查询计划；仅在 EXPLAIN 证明大批量全表/大量扫描时才新增**一个**最小 partial 索引（如 `(tenant_id, expires_at) WHERE status='PENDING' AND is_deleted=false`），不默认新增两个索引，避免写放大 |

**数据演进**

| 项 | 方案 |
|----|------|
| 旧数据兼容 | 新列可空；老 Schedule 无 lease 视为可 claim；老 Snapshot v4 可读（摘要不可解析按 INV-02 降级）；老 Draft 读取派生 EXPIRED |
| 迁移 / 回填 | 仅加列（+经验证确需的最小索引），无回填；迁移幂等；先迁移后滚动部署 |
| 回滚路径 | 先回退应用版本，再 drop 新增列/索引；lease 为瞬态无数据丢失；迁移合并后随 0070 发布（0070 降级不可逆，回退走备份） |

**容量预估**：`task_schedule` 每行新增约 24–40 字节可忽略；默认不新增索引，避免写放大；有界清理控制 Draft/Fire 历史。

### 3.6 接口设计

#### 形态 C：内部函数 / 契约接口

| 函数/契约 | 变化 | 说明 |
|-----------|------|------|
| `Recurrence`（`contracts/scheduling.py:75`） | `cron` validator 调用共享 `validate_cron_expression` | 严格 5 段标准语法；拒绝 6 段、`@alias`、字母扩展/随机（`R/H/L/#` 等）与无合法下一槽（`0 9 31 2 *`） |
| `validate_cron_expression(cron: str) -> str`（contracts） | 新增共享函数 | 词法白名单（数字/`*`/`,`/`-`/`/` 五段）+ `croniter` 可计算下一槽（固定参考时刻 `get_next`，捕获 `CroniterBadCronError/CroniterBadDateError/ValueError`）；Worker `build_rule`、Runtime authoring、Draft 校验复用；contracts 增加 croniter 依赖 |
| `ScheduleModelMaterials` 文档 | `pool_members[].revision` 明确为 **credential revision**；`summary_model` 为完整 `SnapshotModel` 形状字典；SKILL/REMINDER 只填身份（`pool_members=[]`、`summary_model=None`） | 字段形状不变，语义唯一化 |

**处理逻辑：FEAT-01/02/03：Console 准入材料（`resolve_service.py`）**

```mermaid
flowchart TD
    A["resolve(tenant, agent, mode)"] --> M["load ModelDefinition (identity)"]
    M --> B{"mode"}
    B -->|"REMINDER / SKILL"| P["只冻结 identity：id/revision/model_id/protocol<br/>pool_members=[]；不查成员/凭据/摘要<br/>无字段形状变化"]
    B -->|"AGENTIC"| E{"deleted? enabled?"}
    E -->|"否"| X1["MODEL_MISSING / MODEL_DISABLED 准入错误"]
    E -->|"是"| SEL["find_execution_selection"]
    SEL -->|"无"| X2["CREDENTIAL_MISSING"]
    SEL -->|"有"| P2["pool = members JOIN credential.revision<br/>(单一查询)"]
    P2 --> SR{"summary_ref 配置?"}
    SR -->|"无"| OK["返回材料"]
    SR -->|"有"| SL["load summary ModelDefinition + enabled<br/>+ selection + pool(credential revision)"]
    SL -->|"缺失/禁用/无凭据/非法引用"| X3["MODEL_MISSING / MODEL_DISABLED / CREDENTIAL_MISSING"]
    SL -->|"通过"| OK2["summary_model 完整 SnapshotModel 形状"]
```

- Console 仓储新增/调整查询：一次 JOIN 取出成员 + `credential.revision`（按 `member.create_time, member.id` 排序，`ModelDeployment.is_deleted=false`），供 AGENTIC 主模型与摘要模型使用；`_model_materials` 对 REMINDER/SKILL **只读 ModelDefinition 身份**，不调用 `list_members`/selection/summary（删除无消费方模型池查询；模型软删对非 AGENTIC 不阻塞，行缺失才 `MODEL_MISSING`）。
- `_summary_model` 返回完整 SnapshotModel 形状：`{id, revision, deployment_id, model_json:{model_id, protocol, params, base_url}, pool_members:[...credential revision...], summary_model: None}`；校验 enabled 与可执行成员；配置了引用但解析失败抛永久准入错误（`data.admission_code` 对应 `MODEL_MISSING/MODEL_DISABLED/CREDENTIAL_MISSING`，`repair` 沿用映射），未配置/空串才返回 None。
- Worker `agentic/run.py:_compactor`（R-01）：`settings.summary.enabled` 且 `snapshot.model.summary_model is not None`：
  - `ModelTarget.summary_from_snapshot` 可解析 → 构造 `SummaryGenerator`（正常路径，摘要层实际生效）；
  - 不可解析（旧快照/数据损坏）→ **不终止任务**：记录 warning（`agentic_summary_target_unavailable`）+ `record_outcome(CONTEXT_COMPACTION_METRIC, "FAILED"|"SKIPPED", {"layer": "summary"})`，`summary=None`（保留原始上下文、跳过摘要，不回退主模型；其它压缩层照常）；
  - 运行期摘要调用失败/被拒 → 复用既有 `agentic_summary_call_failed`/`agentic_summary_rejected` 降级（不改）。
- 凭据/成员版本诊断：`_frozen_selection` 409 `data` 增加 `deployment_id`/`credential_id`/`expected_revision`/`actual_revision`（仅存在字段，无密钥）；Worker `ConsoleCredentialClient` 保留 context，`ModelPoolError`/`TaskExecutionError` 日志与非密钥错误摘要携带，用户可见错误码不变。

#### 处理逻辑：FEAT-04/05

- **FEAT-04**：`api/schedule_drafts.py` confirm 传入 `quota=ScheduleQuota.from_settings(settings)`；`ScheduleConfirmService.confirm` 在 `_locked_draft` 后、`_mark_confirmed` 前对 `kind == CREATE` 调用 `ensure_schedule_capacity`（同一事务 + 用户 advisory lock）；失败回滚，Draft 保持 PENDING。reject 不传 quota。锁序 Draft→advisory 无环。
- **FEAT-05**：`validate_cron_expression` 细节（R-07）：① strip 后按空白拆分必须 5 段；② 每段仅允许 `[0-9*,/\\-]+`（拒绝字母、`?`、`#`、`L`、`@` 等扩展/随机/别名；月份/星期名称若未来需要须显式白名单扩展，不在本次放行）；③ 通过词法后用固定参考时间构造 `croniter(expr, ref).get_next(datetime)`，捕获 `CroniterBadCronError/CroniterBadDateError/ValueError` 即拒绝（如 `0 9 31 2 *` 无合法触发日期）；④ 返回规范化 strip 字符串。Worker `build_rule`、Runtime `schedule_authoring._recurrence`（不再仅 `len(split)!=5`）、Draft Pydantic 契约三处复用。

#### 处理逻辑：FEAT-06/07：统一槽分区与原子写入（R-02/R-06/R-08）

**统一计划模型（删除多字段重复状态与旧兼容分支）**

```text
OccurrencePlan:
  entries: tuple[PlanEntry, ...]        # 按 scheduled_at 升序；最多一个 FIRE
  dst_events: tuple[DstEventRecord, ...] # 本次消费的 due DST gap 事件
  dst_gap_slots: int                     # 本次消费的 due DST gap 槽数
  slots_consumed: int                    # 派生 = Σ(1 + entry.missed_count) + dst_gap_slots
  next_fire_at: datetime | None
  end_reason: ScheduleEndReason | None

PlanEntry:
  outcome: FIRE | MISFIRE | NON_WORKDAY | CALENDAR_UNAVAILABLE
  scheduled_at: datetime                 # 组内首槽（FIRE 为该执行槽）
  missed_count: int                      # 派生 = slots_count - 1；FIRE 组为 0
  slots_count: int = 1 + missed_count
  dst_resolution: DstResolution | None   # 仅 FIRE 且 fold first
```

- 槽枚举器 `iter_plan_slots(rule, policy, start_pointer, now)`：
  1. 只枚举 **到期的** 本地计划槽（非 gap `utc <= now`）参与分类；未来槽只用于计算 `next_fire_at`，不提前做工作日判定/不计数。
  2. 在枚举阶段应用终点：`until` 之后不再枚举任何槽（next 指针 > until → `COMPLETED`）；`max_occurrences` 按 `remaining = policy.max_occurrences - occurrence_count` 截断枚举，消耗达到剩余数即终止（`EXHAUSTED`），不先枚举再在结算截断；ONCE 只枚举其唯一槽。
  3. 对每个到期槽按时间分类：`stale = utc < now - grace`；`recent = stale_before <= utc <= now`（按 due 顺序）。DST gap 槽（若有）只计 `dst_gap_slots` + 事件，**不计入任何 Fire 的 missed_count**。
  4. `workday_only` 仅对到期非 gap 槽应用日历（False→NON_WORKDAY，None→CALENDAR_UNAVAILABLE）；分别聚合成单个 skip entry（首槽 + slots_count）；不参与 FIRE/MISFIRE 分类。
  5. 对可执行到期槽：`recent` 非空 → 最近一个 `recent[-1]` 生成 FIRE entry，其余（`stale + recent[:-1]`）生成一个 MISFIRE entry；`recent` 为空 → 全部 stale 生成 MISFIRE entry；ONCE 错过 → MISFIRE entry + `ENDED(MISSED)`。
  6. 恒等式：`slots_consumed = Σ(1 + entry.missed_count) + dst_gap_slots`，其中 `occurrence_count` 增量 = `Σ(1+missed_count) + dst_gap_slots`（= Fire 覆盖首槽数 + missed_count 总和 + DST gap 槽数）；纯函数测试锁定该等式。**旧测试 `test_misfire_across_dst_counts_wall_clock_slots` 的 gap 计入 missed_count 口径需更新**。
- **原子写事务固定判定顺序**（`write_fire`，无兼容分支，直接更新 `SchedulerLoop` 与相关测试调用方；R2-01）：
  ```text
  1. 锁定 Schedule 行（SELECT ... FOR UPDATE）
  2. 用新的 SQL 语句（如 database_now）取得锁后 PG 时间并校验完整栅栏：
     status=ACTIVE AND is_deleted=false AND current_revision_id=:revision_id
     AND next_fire_at=:original_pointer AND fire_lease_owner=:token
     AND fire_lease_until > PG_now(after schedule lock wait)
  3. 涉及 FIRE 条目时，在任何业务写入前完成权威配额（admit_fire，含 `pg_advisory_xact_lock` 用户配额锁——**另一个可能阻塞点**）与重叠判定
  4. 所有可能阻塞的锁获取（Schedule 行锁 + 用户配额 advisory lock + 其他行锁）完成后、**首次业务写入前**，做一次**最终租约有效性复核** `fire_lease_until > PG_now`；统一只用 `statement_timestamp()`（在新语句中执行，或合并进已有权威查询的 `statement_timestamp()` 取值；不使用 `clock_timestamp()`），不新增独立数据库往返；若租约已过期则零业务写入退出并记 `schedule_fire_lease_lost`
  5. 若权威判定要求重新准入（预检拒绝但此处恢复允许）：
     零业务写入退出事务，保留当前 claim/lease，返回 PRECHECK_RACED_ALLOW
  6. 确定最终处理结果（FIRE / SKIPPED / FAILED_ADMISSION / 仅 skip entries）
  7. 统一写入全部 Fire（含 MISFIRE/WORKDAY/CALENDAR 跳过台账与 FIRE）、Execution、TaskEvent、DST 事件
  8. occurrence_count += slots_consumed（一次）、更新 next_fire_at/last_fire_at/end_reason、清除 fire_lease_owner/until
  9. 提交
  ```
  - MISFIRE/NON_WORKDAY/CALENDAR_UNAVAILABLE 条目写 `SKIPPED(skip_reason)` Fire（首槽+missed_count）；FIRE 条目写 `EXECUTION_CREATED` Fire + Execution（经权威判定成功）；`last_fire_at` 仅 FIRE 创建时写。
  - **Fire 与 Execution 非预期唯一键冲突统一整计划回滚**（R2-01）：`Fire` 用普通 INSERT（或冲突即抛错）；Execution 插入不得再沿用 `fire.py:706-736` 的“冲突后查已有 ID 直接返回”行为，改为任一约束冲突抛出并回滚整个事务（不部分推进指针/计数、不提交任何 skip 台账）。
  - 冲突回滚后重新读取 Schedule 权威状态：
    - 先确认 `next_fire_at`/`current_revision_id`/`status` 是否仍与本次 claim 匹配（**TASK-009 实现时先只验证这些既有事实，不引入租约列；TASK-010 引入 `fire_lease_*` 后叠加“有效租约仍匹配”条件**）；若不匹配（已被其他事务推进或状态变化）→ 视为 superseded，本轮丢弃；
    - 仅当权威状态仍全部匹配（数据不一致异常）才在短事务锁行后标记 `NEEDS_ATTENTION(FIRE_CONFLICT)`（已标记则 no-op），记录高优先级日志/指标；**禁止静默关联未经验证的历史 Execution**。
  - 删除旧 `_advance_conflict` 与 `action` 兼容分支；`write_fire` 调用方（`SchedulerLoop`、fixtures）同步改用 `entries` 模型。

#### 处理逻辑：FEAT-08/09：渠道校验与预检

- **FEAT-08（单次查询读取渠道）**：`SchedulerLoop._process` 与 `ScheduleService._admit` 读取当前 Revision 时用同一 LEFT JOIN 查询取得 `(revision, delivery_channel, route_active)`：`task_schedule_revision LEFT JOIN task_delivery_route ON tenant_id + id = revision.delivery_route_id AND is_deleted=false AND status='ACTIVE'`；不再单独多打一次 DB。`revision.delivery_intent == 'PUSH'` 且 `route_active` 为假/通道不在 `OUTBOUND_CHANNELS` → 直接构造 `AdmissionOutcome(error=AdmissionError("SCHEDULE_DELIVERY_UNSUPPORTED", True, REPAIR_ACTIONS[...]))` 不调用 Console；通过则以 `delivery_channel` 传 `admission_request_from_revision`，`ScheduleAdmissionService.admit` 中 `delivery_capability_error` 生效。
- **FEAT-09（批次只读预检，R-04/R2-03）**：
  - **统计定义共享**：预检与权威 `admit_fire` 复用 `schedule_quota.py` 的同一套定义/helpers：有效 Fire 状态集合 `COUNTED_FIRE_STATUSES`、AGENTIC 统计条件、非终态执行集合 `OPEN_EXECUTION_STATUSES`、租户/用户过滤谓词、`local_day_window`、拒绝原因枚举与阈值判断；不维护两套配额规则。批量预检新增在 `schedule_quota.py`（或复用其 SQL 构造器），按批次输入返回各 Schedule 的 `FireAdmission`/重叠结论。
  - 预检在领取批次后**每批次执行一次**（不是每条 occurrence 一次），只读、不取 advisory lock：
    - quota：输入按 `(tenant_id, owner_user_id, revision.timezone, local_day_window_start, local_day_window_end)` 分组（同一用户/同一时区日窗口只算一次），用常数条 SQL 计算各组每日 Fire / 每日 Agentic Fire / 用户级非终态并发执行数；**禁止按每个用户的相关子查询 N 次执行**（先物化输入分组 `VALUES`/临时 CTE，再聚合 + JOIN/LEFT JOIN 回填，确保 DB 工作量随组数线性且每个组只统计一次；以 EXPLAIN 验证无嵌套循环重复扫描）；
    - overlap：一条 SQL 对批次 `(tenant_id, schedule_id)`（物化集合/unnest）用 `EXISTS` 查询 `task_execution` 阻断根（条件复用 `_has_blocking_root` 同一谓词），返回需 skip 的 schedule 集合。
  - **权威配额查询优化评估**（R2-03）：正式 `admit_fire` 当前 AGENTIC 最多 3 次计数（daily total / daily agentic / open executions）；评估将 daily total 与 daily agentic 合并为一次条件聚合（`COUNT(*) FILTER (WHERE ...)`）得到 2 次查询，以真实 `EXPLAIN (ANALYZE, BUFFERS)` 与本需求同负载 A/B 数据决定是否采用；若合并 JOIN 成本更高则保留原实现。无论采用与否，预检与权威查询必须共享统计谓词。
  - 预检结论只用于“决定是否跳过材料准入”；**正式写事务的权威判定 SQL 保持既有语义**（`admit_fire` 1 次 advisory + 计数查询/优化后查询、overlap 查询），正常路径不按 occurrence 复制预检查询；正常路径新增成本仅为批次级只读查询，需在 S-11 按 SQL/事务/Buffer/WAL/DB 时间量化并与同负载基线对比。
  - 预检为 skip：跳过 Admission，进入固定顺序写事务（见 FEAT-06）；锁内权威判定在**任何业务写入之前**执行：
    - 仍拒绝 → 写 `SKIPPED` Fire/事件/推进（与现路径一致）；
    - 已允许（竞争恢复）→ **零业务写入退出事务**（前面的 MISFIRE/其他条目也不得已写入）、不推进、不释放 lease，返回 `PRECHECK_RACED_ALLOW`；调用方在**同一个 claim/lease** 下继续做正式准入（锁外，渠道/材料），再进入权威写事务完成；若 lease 已过期则写事务锁后栅栏拒绝，绝不在同 drain 热循环。
  - 预检为允许：做 Admission 后进入权威写事务；写事务内若权威判定变为拒绝仍按现状写 SKIPPED（准入调用浪费可接受，少见）。

#### 处理逻辑：FEAT-10/14：租约、坏行、并行（R-03/R-08/简化项）

- **时间口径**：`run_fire_forever` 每个外层 drain 取一次 `moment` 用于计划槽/grace/misfire 判定；**租约领取/过期/写复核使用 PG 当前时间**（`database_now`/`statement_timestamp()`），不复用 `moment`。
- **单 SQL 批量领取**（`_claim_due_schedules`）：
  ```sql
  WITH candidates AS (
    SELECT id FROM task.task_schedule
    WHERE status='ACTIVE' AND is_deleted=false
      AND (current_revision_id IS NULL OR (next_fire_at IS NOT NULL AND next_fire_at <= :moment))
      AND (fire_lease_until IS NULL OR fire_lease_until < statement_timestamp())
    ORDER BY next_fire_at NULLS FIRST, tenant_id
    FOR UPDATE SKIP LOCKED LIMIT :limit
  )
  UPDATE task.task_schedule s
  SET fire_lease_owner = :batch_token,
      fire_lease_until = statement_timestamp() + (:lease_sec * interval '1 second'),
      update_time = statement_timestamp()
  FROM candidates c WHERE s.id = c.id
  RETURNING s.id, s.tenant_id, s.agent_id, s.owner_user_id, s.current_revision_id,
            s.next_fire_at, s.occurrence_count
  ```
  `batch_token = f"{instance_id}:{uuid4().hex}"`（长度校验 ≤128），同批共享；每条 `DueSchedule` 保留领取时原始 `next_fire_at` 作为 `original_pointer` 用于写事务 CAS。**领取查询必须先通过 S-11 的查询计划验证**（大量未来 Schedule + 少量到期 + 零/极少量坏 Revision）：现有 `ix_task_schedule_due` 主要服务 `next_fire_at` 范围扫描，新增 `OR current_revision_id IS NULL` 与 `NULLS FIRST` 可能破坏索引使用；实现前用 EXPLAIN 验证扫描行数/Buffer/耗时，若计划退化则不提前加索引而是拆分查询（例如到期行走纯 `next_fire_at <= :moment` 索引扫描；空 Revision 坏行用单独有界查询/partial index 仅在证据证明必要时增加）。
- **坏行处理覆盖为空**（R-08）：领取条件不再要求 `current_revision_id IS NOT NULL`；`next_fire_at IS NULL` 的 ACTIVE 且 revision 为空也会被领取。`_process_one` 检测 `revision_id is None` 或 Revision 缺失/解析失败/`build_rule` 失败 → 短事务锁 Schedule（校验 status/lease token，锁后用新语句复核租约）→ 置 `NEEDS_ATTENTION`（`attention_reason ∈ {REVISION_MISSING, RECURRENCE_INVALID}`）、`next_fire_at=NULL`、清 lease、写 SCHEDULE 事件；记录 `schedule_invalid_state_total{reason}`。
- **写事务全栅栏与锁后复核**（R2-02/三次评审）：先 `SELECT ... FOR UPDATE` 获取 Schedule 行锁；**锁等待结束后使用新的 SQL 语句**（`database_now(session)`，其 `statement_timestamp()` 是该新语句起点 = 锁后时间）取得 `PG_now`，再校验：`status='ACTIVE' AND is_deleted=false AND current_revision_id=:revision_id AND next_fire_at=:original_pointer AND fire_lease_owner=:token AND fire_lease_until > PG_now`（`:original_pointer` 是领取时原始扫描指针，不是聚合后的最新执行槽）。不得使用锁查询语句的 `statement_timestamp()`（锁等待前时间）判定租约。此外，`schedule_quota.py:121` 的 `pg_advisory_xact_lock(tenant,owner,...)` 在同用户大量同时到期时可能长时间等待，导致通过第 2 步后租约过期；因此在**全部可能阻塞的锁获取完成后、首次业务写入前**执行最终租约复核（合并到已有配额/重叠 SQL 中取 PG 当前时间，统一只用新语句/已有权威查询的 `statement_timestamp()`，不使用 `clock_timestamp()`，不新增额外往返），过期则零业务写入退出并记 `schedule_fire_lease_lost`。任一栅栏不满足 → 零写入丢弃，记录 `schedule_fire_superseded` 或 `schedule_fire_lease_lost`（token 不符/过期）指标；不引入续租机制。
- **并行 drain 与领取量**（R2-02）：**`claim_size = min(scheduler_batch_size, scheduler_admission_concurrency)`**（已去掉 `* 2`）；每轮一次 claim 不超过即时并发能力，领取后全部可立即进入处理（`asyncio.Semaphore` 许可数等于/不少于 claim_size，不让已领取任务排队耗租约）；如采用动态补充任务，则只领取当前空闲许可数（`sem = len(available_permits)`）能够立即处理的数量。配置项 `SharedSettings.scheduler_admission_concurrency` / `scheduler_fire_lease_sec`：
  - 租约预算必须覆盖整个处理过程：Revision 读取（含渠道 JOIN）、平台设置读取、批次预检、Console 准入请求（HTTP 超时）、以及写事务等待行锁的余量；启动/配置校验定义预算上界（Console 超时 + 设置超时 + 预检/组装预算 + 写锁等待余量），必要时在配置校验中拒绝过小值；
  - **不增加自动续租机制**；若极端慢操作导致租约过期，写事务栅栏拒绝并留指标，由下一副本重试（正确性不丢，只浪费一次准入）。
  - 单条异常捕获继续；不再使用 growing `seen` 列表（lease 已过滤已领取行；竞争路径保留 lease 复用同一 claim）。
- **生命周期清理 lease**：pause/cancel/update affecting/resume/NEEDS_ATTENTION 迁移在锁内清 `fire_lease_owner/until`，使旧 token 写事务栅栏失败。

#### 处理逻辑：FEAT-11：维护循环降级（R-06/R2-04）

- 现状：`LeaderLease`（`packages/common/src/muad_common/leader_election.py`）Redis 正常时保证单实例；`LeaderUnavailable` 时 `acquire/confirm` 返回 False，**没有 PG 降级**；三个不变量循环（DeadlineSweeper、reclaim_expired、HumanTimeoutLoop）当前 leader-only，Redis 不可用时停止，残留执行长期阻断 `SKIP_IF_RUNNING`。
- **设计目标（三次评审修订）**：区分**并发互斥**与**单位时间扫描次数有界**。仅每 tick 获取/释放 advisory lock 只能限制同时执行者，错峰 tick 的副本 A(0.000s)→B(0.100s)→C(0.200s) 可在一个维护周期内先后扫描多次；因此 PG 降级执行权必须**跨维护周期保持**，直到 Redis 恢复或进程/循环退出。分层职责：
  1. Redis leader：正常情况单 leader；若 PG 降级持有者探测到 Redis 恢复，释放降级权并回到 Redis leader。
  2. PostgreSQL 协调：Redis 不可用/局部分区时用 session advisory lock 选一个持有者**跨周期持有**该 loop 的执行权；其他副本每 tick 仅做 O(1) `pg_try_advisory_lock` try（失败即跳过，不扫描业务表）。全局业务扫描执行者至多：正常 1（Redis leader）；全部 Redis 不可用 1（PG 持有者）；局部网络分区 **至多 2**（Redis 侧 leader + PG 侧 fallback 各 1，直到 fallback 下一周期发现 Redis 恢复并释放）。不变量允许**有界重复**（分区窗口 ≤2 执行者/周期），禁止重复状态迁移。
  3. 行锁与 CAS（`write_terminal` 条件更新、`_reclaim_task` 行锁复核、HumanTimeout 行锁/CAS）：正确性最终保障。
- 实现：
  1. `LeaderLease` 暴露最近失败原因（如 `unavailable` 状态/枚举），区分“Redis 可用但他人持有”与“Redis 不可用”。
  2. 维护 helper（Worker `worker/leader_fallback.py` 或 `muad_common` 注入 engine/session_factory）：
     - Redis 正常：保持现有单 leader 行为。
     - `LeaderUnavailable`：尝试 PG session advisory lock `pg_try_advisory_lock(hashtextextended('muad:maintenance-fallback:<loop>:<scope>',0))`；**获得者在生命周期内持续持有该锁与专用连接**，按既有间隔执行有界维护批；未获得者每 tick 只做一次轻量 try-lock。
     - 持有者每个维护周期先尝试 `LeaderLease.ensure()` 探测 Redis 恢复；恢复则显式解锁、关闭专用连接并回到 Redis leader 路径；循环退出/取消同样释放。
  3. **专用连接与释放安全**：使用与共享业务池分离的专用连接/独立连接预算（每副本每 loop 至多 1 条），长期持有也不挤占业务连接池；`finally` 执行 `pg_advisory_unlock`，解锁失败/取消/异常/连接不确定时调用 `invalidate()`/终止底层会话（PG 关闭连接自动释放锁），**绝不把带锁连接归还连接池**；启动/容量核对计入该专用连接预算。测试覆盖取消、异常、Redis 恢复释放、连接断开重夺。
  4. 三个不变量循环（deadline sweep / reclaim / human timeout）接入该 helper；保留清理/工作区维护保持现有 leader-only 行为（不在此次降级范围）。
  5. **指标分层**：分别统计协调查询（如 `maintenance_leader_coordination_total{source=redis|pg_try|pg_unlock,outcome}`）与实际业务扫描（`maintenance_scan_total{loop,runner=redis|pg_fallback}`，`runner` 为闭集），便于验收区分 O(1) try 与全量维护扫描。
  6. IO 边界与验收：故障期每副本每 tick 的 try 为 O(1)；业务扫描次数按固定维护周期统计有界（全 Redis 故障 ≤1/周期；分区 ≤2/周期），不随副本数增长；S-11/E-05 以 1 vs N 副本、**错峰启动/错峰 tick**、固定时间窗口累计业务扫描次数及分区模拟验证，并用行锁/CAS 测试证明无重复状态迁移/事件。

#### 处理逻辑：FEAT-12/13/15/16

- **FEAT-12 预览**：`render_schedule_draft_preview` 增加模式行（新消息键 `schedule_draft_mode` + 三模式标签）、执行内容（既有 `schedule_draft_what`，截断+markdown 转义）、依赖（使用 `preview.dependency_labels` 业务名称，如 Skill 名称/工具业务名称；不输出 UUID/内部 key）、预算（既有 keys）、投递目标；UPDATE 保留差异。`SchedulePreview` 增加 `dependency_labels: list[str] = []`（默认空保持解析兼容）；Worker `build_preview` 从已解析材料生成业务名称；标签无法取得时显示数量“依赖 N 项”而非内部标识。确认授权链不变。
- **FEAT-13 Draft**：
  - 读面单查询（R-13）：`owned_draft`/`load_draft` 的 SELECT 同时用 SQL 派生有效状态，例如 `SELECT draft, CASE WHEN draft.status='PENDING' AND draft.expires_at <= now() THEN 'EXPIRED' ELSE draft.status END AS effective_status`（或同查询返回 `now()` 并本地派生），不单独调用 `database_now`；`draft_response` 使用该有效状态。确认端点已有一次 `database_now`，`_check_state` 语义不变。
  - 保留循环新增 draft 流：① 过期 PENDING 批量转 `EXPIRED`（`UPDATE ... WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED LIMIT batch)`，幂等）；② 清理 `EXPIRED/CANCELLED/REJECTED` 且超过 `max_draft_history_days` 的 Draft：先摘 `task_submission.schedule_draft_id=NULL`，再删 Draft（保留 CONFIRMED）；报告/日志新增计数；游标沿用有界约定。索引先验证既有索引与 EXPLAIN，仅必要时加一个最小 partial 索引（见 §3.5）。
  - 新增 `PlatformSettings.schedule.max_draft_history_days`，同步 Console catalog、前端 i18n 词条、contract/settings 与架构 wiring 测试。
- **FEAT-15 最近 Fire（R-05）**：`list_page` 已取得分页 Schedule 行，使用 `LEFT JOIN LATERAL (SELECT ... FROM task.schedule_fire f WHERE f.tenant_id=s.tenant_id AND f.schedule_id=s.id AND f.is_deleted=false ORDER BY f.scheduled_at DESC, f.id DESC LIMIT 1) latest ON true`；`detail`/单 Schedule 使用同结构。先验证现有唯一索引 `uq_schedule_fire_occurrence (tenant_id,schedule_id,scheduled_at)` 的反向索引扫描可满足；默认不新增索引。
- **FEAT-16 诊断/指标**：
  - API-09 409 data 非密钥诊断；Worker 日志/错误摘要含非密钥上下文；不进入用户推送正文。
  - 指标（全部登记 `metrics.py` CATALOG，label 有界）：
    - 复用既有：`scheduled_fire_total{status}`、`schedule_fire_skipped_total{reason}`、`schedule_admission_failed_total{reason}`、`schedule_due_lag_seconds`、`schedule_active_count`、`schedule_needs_attention_count`；
    - 新增：`schedule_admission_total{status}`（`ok/failed_permanent/failed_transient/skipped_precheck/superseded/lease_lost`）、`schedule_admission_duration_seconds` **延迟桶族**（复用 runtime `record_latency` 语义：`_le_<bound>`/`_sum`/`_count`，在 worker metrics 抽取共享 helper 或复用同一实现，可算 P95/P99；不用“最近值 Gauge”）、`schedule_fire_lease_lost_total`、`schedule_invalid_state_total{reason}`、`schedule_precheck_raced_total`、`schedule_fire_claim_total{outcome}`；
    - 维护降级区分指标：`maintenance_leader_coordination_total{source=redis|pg_try|pg_unlock,outcome}`（协调查询）与 `maintenance_scan_total{loop,runner=redis|pg_fallback}`（实际业务扫描，runner 为闭集），供固定窗口扫描次数验收；均登记 CATALOG。

#### 处理逻辑：FEAT-17：Skill 输出边界失败与产物/终态口径修复（平台侧）

**现状证据（Run `3c3258ae-7d8e-428a-a2c4-be738440b90a`，2026-12-17）**

- 工具 `execute(skill=incident-db-query, action=gptrawlog)`：`status=OK`、`business_status=FAILED`、`failure_layer=CONTENT`、`error_code=SKILL_EXECUTION_FAILED`、`exit_code=0`、`output_truncated=true`、`retry_disposition=BLOCK`、`agent_disposition=CONTINUE`；`TOOL_RESULT` artifact preview 才含 `output_notice="SANDBOX_OUTPUT_LIMIT"`、`outputs:[{size:1364809, artifact_id:null}]`。
- 代码证据：`packages/agent-core/src/muad_agent_core/sandbox/spec.py:36`（`SANDBOX_OUTPUT_LIMIT_BYTES=64KiB`）；`sandbox/runner.py:355-390`（超限终止并抛 `SandboxOutputLimit`）；`skill/sandboxed.py:236-241,409-446`（`output_notice="SANDBOX_OUTPUT_LIMIT"`，仍 `collect_outputs_async`）；`tools/outcome.py:537-610`（失败/截断 → `SKILL_FAILED_CODE`/`CONTENT`/`BLOCK`/partial）；`apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py:1231-1251`（`output_notice is None` 才登记输出）；`packages/agent-core/src/muad_agent_core/agent/failure.py:213-270`（成功清除 pending 仅限同 tool/operation/target）；`finalization/render.py:90-110`+`run_service.py:4499-4535`（成功终态追加 pending failure 脚注）；`apps/console-platform/backend/src/muad_console_platform/application/execution_export_view.py:140-150,376-392,630-657`（Run 汇总计入后置记忆整理调用、`failure_evidence` 为空）。

**方案**

1. **输出边界语义拆分与优先级（INV-20）**
   - `sandboxed.py`：`SandboxOutputLimit`（stdout 或 stderr 流 collector 溢出）使用新常量 `STDOUT_LIMIT_NOTICE = "SKILL_STDOUT_LIMIT"`；`SkillOutputLimitError`（输出目录文件数/单文件/总大小超限）继续 `SANDBOX_OUTPUT_LIMIT`；`SkillOutputPathError` 保持 `SKILL_OUTPUT_PATH_INVALID`。错误码文案准确描述为“技能标准输出或错误输出超过限制”，不拆分为两个码。
   - **通知优先级**：多故障共存时最终 `output_notice` 取目录安全/路径违规 > 输出目录限额 > 流超限（`SKILL_OUTPUT_PATH_INVALID > SANDBOX_OUTPUT_LIMIT > SKILL_STDOUT_LIMIT`），固定诊断证据同时保留 `output_truncated`、原始 `result_error_code` 等事实；不得让后捕获的目录异常覆盖成可登记状态，也不得让 `output_truncated` 诱发的 `result_error_code` 掩盖真实 stdout/stderr 超限原因。
   - 新增错误码 `SKILL_STDOUT_LIMIT`：`packages/api-kit/src/muad_api/error_codes.py`、`config/api-messages.yaml`（422、非可重试、zh/en 文案）、`tests/contracts/test_skill_sandbox_contracts.py` 映射表；`config/agent-messages.yaml` 新增 `failure.SKILL_STDOUT_LIMIT.title/next` 与 `failure.SANDBOX_OUTPUT_LIMIT.title/next`（具体可操作：大结果写文件、缩小输出；不提示“联系管理员”），`failures.py:_execution_hint` 优先映射这两个码。底层 `SandboxError.code` 与既有 `SANDBOX_OUTPUT_LIMIT` 异常契约保留。
   - `skill_result_outcome(..., output_notice: str | None = None)` 与 `result_profiles.validate_result_profile` 明确契约优先级：① 显式结果契约失败（非 `output_truncated` 原因）保留既有 `result_error_code` 契约失败语义，同时诊断可携带 `output_notice`，但**不可作为补救证据、按既有结果契约处理**；② 仅由 `output_truncated` 诱发的 profile 失败在结果上单独标记 `profile_failure_cause=TRUNCATION`，保留 `result_error_code` 诊断事实，但工具主 `error_code` 取 `output_notice`（`SKILL_STDOUT_LIMIT`/`SANDBOX_OUTPUT_LIMIT`），保证真实超限原因可诊断；③ 失败分支当最终 `output_notice ∈ {SKILL_STDOUT_LIMIT, SANDBOX_OUTPUT_LIMIT}` 且无更高优先级目录/路径错误时，输出 `error_code=output_notice`、稳定 `error_message`（不塞原始 stderr/正文）、`failure_layer=CONTENT`、`retryable=False`、`retry_disposition=BLOCK`；`output_truncated` 保持真实值；`ExecutionEvidence.diagnostic` 携带闭集 `{"output_notice": ..., "output_truncated": ..., "profile_failure_cause"/"result_error_code": ...}`（加入 `_audit_diagnostic` 与 `ToolCallRecord` `DIAGNOSTIC_KEYS` 白名单），`tool_call_audit.diagnostic_json`/导出 `tool_calls.diagnostic` 显示准确原因；`error_code` 在 `calls.csv`/`failures.csv`/诊断/failure hint 一致。
   - 更新调用点：`skill_tools._skill_tool_result`、`agentic_skills._result_text` 传 `output_notice=result.output_notice` 与 completion/profile 事实；`skill_execution_outcome` 从负载读取并透传，Worker `execution_outcomes._outcome_fields` 得到精确 `error_code/error_message/diagnostic`。

2. **可信完成事实与共享产物登记资格（INV-21）**
   - **可信完成事实**：不自解析 JSON/Excel 等业务内容猜测完整性。Runner 在 `SandboxResult` 记录中性事实（如 `process_completed` / `terminated_by_host`）：仅当进程在未被宿主强制终止的情况下自然退出（`exit_code==0` 且 wait 已自然完成；即使同时发生输出流截断）才为真；超限触发宿主终止、超时、取消或终止未确认均为假。当前 `sandbox/runner.py:367-380` 检测溢出即终止，需调整为可区分“溢出但 wait_task 已自然完成”与“溢出后宿主强制终止”。`SkillExecutionResult` 携带该完成事实（如 `completion_proven` / `terminated_by_host`），并结合 `result_profiles` 的结果契约状态判定“完整性可验证”。
   - **结果契约三态**：`result_profiles` 当前 `output_truncated` 时提前中止校验（`result_profiles.py:237`），必须明确区分并传递 `contract_state`：`PASSED`（已明确校验通过）、`FAILED`（已明确校验失败）、`UNVERIFIED_DUE_TO_TRUNCATION`（因输出截断无法完成校验）。第三态可把工具主错误准确归因为 `SKILL_STDOUT_LIMIT`，但不得仅凭未发现其他契约错误就视为通过；对要求显式结果契约的 Skill，第三态保守按不可补救/不登记处理，避免放宽既有执行契约；`FAILED` 保留既有契约失败语义且不可补救。
   - **共享纯判定函数**：在 agent-core Skill 层（如 `skill/outputs.py` 或 `skill/contracts.py` 内纯函数）提供 `assess_skill_outputs(result)` 返回闭集 `registerable` / `remedy_eligible` / `reason`，Runtime 与 Worker 必须复用，不得各自写状态条件。判定优先级固定：
     1. `output_notice` 为 `SKILL_OUTPUT_PATH_INVALID`（含路径/symlink 违规）或 `SANDBOX_OUTPUT_LIMIT`（目录文件数/单文件/总大小超限）⇒ `registerable=false, remedy_eligible=false`（即使 `status=SUCCEEDED` 或同时存在 `SKILL_STDOUT_LIMIT`/`exit_code=0`；目录安全判定始终优先）。
     2. 存在显式结果契约失败（`contract_state=FAILED`）或 `UNVERIFIED_DUE_TO_TRUNCATION` 或既有安全边界拒绝 ⇒ 登记按既有结果契约处理，`remedy_eligible=false`（截断导致无法验证时主错误仍可归因为 `SKILL_STDOUT_LIMIT`，但不得补救）。
     3. `output_notice == SKILL_STDOUT_LIMIT` ⇒ 仅当可信完成事实为真（`exit_code==0`、未被宿主强制终止）、`contract_state` 为 `PASSED` 或该 Skill 无显式结果契约、且输出目录收集无目录/路径错误 ⇒ `registerable=true, remedy_eligible=true`；否则（进程被强制终止/完整性未知/契约无法验证等）`registerable=false, remedy_eligible=false`，扫描结果仅作诊断，不发布 artifact。
     4. 正常退出且输出完整（无 notice）⇒ 沿用既有正常登记逻辑（`registerable=true`）；其他失败/状态保持既有不登记语义。
   - **必需产物完整登记约束（P0）**：Runtime/Worker 当前单文件登记失败会继续处理其他文件；必须记录本次必需产物集合与逐项登记结果（直接使用当前收集结果与登记结果，不新增数据库查询）：必需产物集合非空、全部必需产物登记成功才可形成完整补救引用集。任一必需产物登记失败时，失败证据保留所需产物数/失败诊断（可定位 `relative_path`/错误码，非密钥）并置 `all_required_registered=false`，不得只把成功登记的产物作为完整 `artifact_refs` 从而错误解除 pending；同一产物重复交付按不可变引用集合去重，不增加已完成数量。
   - Runtime `SkillTools._register_outputs` 与 Worker `register_skill_outputs` 均改为调用 `assess_skill_outputs`；Worker 原条件 `status is SUCCEEDED or output_notice == SKILL_STDOUT_LIMIT` 删除（它会在 `status=SUCCEEDED + output_notice=SANDBOX_OUTPUT_LIMIT` 时误放行目录限额）；登记仍走既有路径/租约/版本校验，失败仅降级日志但必须保留登记失败事实。失败结果 payload 只返回已登记 `outputs`（含 `artifact_id`、不可变版本/校验和）并携带必需产物总数/登记失败诊断，使模型可经 `deliver_artifact` 补救；Workspace 路径交付契约不放宽——Runtime 记录本次失败调用被共享判定拒绝的输出（workspace-relative 路径与原因），`deliver_artifact(path=...)` 在重新登记前校验该路径是否属于被拒绝/不完整产物，若是则拒绝登记/交付（不能绕过共享资格判定），诊断无宿主路径/密钥。
   - 组合故障测试必须覆盖：stdout 超限+输出目录超限；stdout 超限+路径非法；`exit_code=0`+输出目录超限；stdout 超限+显式结果契约失败；stdout 超限后强制终止（仅诊断不登记）；stdout 超限且自然完成+完整（登记）。

3. **失败提示与 pending failure 关联解除（INV-22）**
   - **失败产物引用**：当输出边界 CONTENT failure 的工具结果包含通过 `assess_skill_outputs` 的已登记产物时，失败证据/信号携带中立 `FailureArtifactRef`（`artifact_id`、不可变 `version`、`checksum`、来源 `tool_call_id`），仅包含本次失败调用产生且完整可补救的产物；若失败调用无此类产物（例如被强制终止/目录限额/路径违规/契约失败），引用为空 ⇒ 后续任何 `deliver_artifact` 都不能解除 pending。
   - **中立交付事实**：Runtime `deliver_artifact` 构造中立 `DeliveryFact`（`tool_call_id`、`artifact_id`、不可变 `version`、`checksum`、`confirmed`、`delivery_outcome`）随 `ToolResult`/`ExecutionOutcome`/`FailureSignal` 传递；Agent Core 只消费中立事实，不依赖 Runtime 附件工具实现。只需复用已加载的 `Artifact` 行（`id/version/checksum`）与登记返回的版本信息，不新增数据库查询。`confirmed` 仅在交付结果确认成功时成立；`UNCONFIRMED`/失败/超时不为真；`already_delivered` 仅在同一不可变版本且匹配失败产物来源时可作为已确认事实。
   - **共享纯判定函数**：在 `agent/failure.py` 提供纯函数（如 `output_failure_fully_remediated(evidence, delivery_fact, previously_confirmed)`）由 `update_failure_state` 调用，**完整补救成立 = 产物完整性可证明 AND 必需产物集合非空 AND 全部必需产物登记成功 AND 全部对应不可变版本确认交付**。必须同时满足：当前 `last_failure.failure_layer=CONTENT`、`failure_pending=true`、`code ∈ {SKILL_STDOUT_LIMIT, SANDBOX_OUTPUT_LIMIT}`；`delivery_fact.confirmed=true`；失败证据标记 `all_required_registered=true`、必需产物集合（`required_count`）非空且等于完整可补救 `artifact_refs` 数量（任一登记失败则不得缩小集合）；交付的 `artifact_id` + 不可变 `version` + `checksum` 与其中一条 ref 完全一致（同 Run 其他产物、历史产物、同路径被覆盖生成的其他版本均不匹配）；全部必需 ref 均已被确认交付（`FailureState` 记录该失败调用已确认交付的不可变引用集合；同一产物重复交付按集合去重不增加数量；支持分多次交付累积；部分交付不解除，不能因一个成功掩盖其余必需产物缺失或登记失败）。
   - **关联判定优先于同工具成功清除**：现有 `failure.py` 成功分支会按同 tool/operation/target 清除 `failure_pending`。对输出边界 CONTENT failure（`code ∈ {SKILL_STDOUT_LIMIT, SANDBOX_OUTPUT_LIMIT}`），必须先走上述关联判定且仅由其解除；另一次 `execute` 同 skill/工具成功不得绕过关联判定清除原输出失败 pending；仅 `deliver_artifact` 携带的确认 `DeliveryFact` 可参与解除。
   - **恢复与重放（P1）**：`FailureArtifactRef`、`all_required_registered`、必需产物计数/登记失败诊断、`FailureState` 已确认交付集合必须进入现有 `termination.py` 序列化/反序列化（`as_payload`/`from_payload`）、`agent/recovery.py` 事件重放与 `execution_checkpoint.py`/Worker `agentic/run.py` 恢复路径（复用现有事件事实传递，不新增表/查询）。部分交付后 Checkpoint 恢复须保留已交付集合；全部交付后事件重放仍为 pending=false；新失败替换旧失败时不继承旧失败的补救集合；缺少关联证据时保守保持 pending。满足后仅设 `failure_pending=False`，保留 `last_failure`、`unknown_write_targets`/blocked attempts/安全 gate 等全部技术证据；未验证写与安全 gate 约束绝不被该解除清掉；普通执行失败（非输出边界 CONTENT）交付文件不解除。其他失败类型/工具仍按现有规则。
   - `render_pending_failure`：使用新 hint（`SKILL_STDOUT_LIMIT`/`SANDBOX_OUTPUT_LIMIT` 不再落入泛化 `SKILL_EXECUTION_FAILED`）；已有 `if disclosure in final_text` 去重保留。`run_service._append_pending_failure` 仅在 `failure_pending` 仍为 true 时追加，故完整补救交付后不再追加矛盾脚注；模型正文中自然语言解释不加额外硬匹配。
   - 导出/审计的 `failure_evidence` 保留失败事实（即使 pending 已解除），供事后复盘。

4. **导出包统一调用分类与失败证据投影（INV-23）**
   - **一次投影、全部汇总共用**：新增 `_project_model_calls(bundle)` 一次性为每条模型调用生成 `scope`（Run：`RUN`/`POST_RUN`；Task：`TASK`）与 `scope_basis`（`WORKLOAD`/`DEDICATED_EVENT`/`RUN_END_TIME`/`DEFAULT_RUN_UNKNOWN`/`TASK_EXECUTION`），`_model_calls`、`_summary`（`model_call_count`、`total_model_latency_ms`、模型 `retry_count`、`slowest_steps` 中的模型条目、任何模型 Token 汇总，若字段存在）都只消费该投影结果，避免重复遍历/口径分叉；`model_calls` 完整明细保留全部调用与 `scope/scope_basis`。
   - **分类顺序与当前限制**：`BACKGROUND` 只是模型池资源调度类别，不能单独归为 `POST_RUN`——Run 内上下文压缩摘要（`executor.py:1386`）与 Run 结束后的记忆整理（`memory_consolidation.py:229`）都使用 `BACKGROUND`。固定分类顺序：① 明确的记忆整理调用归属（专用事件/归属字段可证明属于记忆整理）⇒ `POST_RUN`；② 明确的主模型或 Run 内摘要调用归属 ⇒ `RUN`；③ 缺少业务归属时，以 Run 结束时间为界辅助：Run 已结束、`create_time` 与 `end_time` 均存在且 `create_time > end_time` ⇒ `POST_RUN`，否则 `RUN`（`scope_basis=RUN_END_TIME`）；④ Run 尚未结束或时间缺失/证据不足 ⇒ 默认 `RUN`（`scope_basis=DEFAULT_RUN_UNKNOWN`），不得凭空认定为后置调用；⑤ Task 导出保持既有自身执行口径，不应用 Run 后置过滤。代码事实是当前 `model_invocation_audit` 无 workload/scope 列（`audit_writer.record_model_invocation` 字段集与 `memory_consolidation` 复用原 `run_id`），且审计行 `create_time` 是写入时间、批量写入/记忆整理会偏移；因此本次不新增逐行查询、数据库字段或复杂关联，采用上述顺序并在导出 `summary.model_call_scope` 中显式给出 `basis` 与 `limitations`（含审计写入时间非精确调用时间、无法区分无归属字段的后置调用、BACKGROUND 不能单独判定阶段等），供读者判断。
   - **`failure_evidence` Console 侧投影**：不导入 Runtime `finalization/facts.py`（避免 Console→Runtime 应用层依赖）。优先复用 Console 已有 `diagnosis` 与工具审计投影（`bundle.calls.tools`/`ToolCallRecord` 数据）；若确需共享纯数据投影则下沉到共享包，但不得引入运行时依赖。将已确认工具失败（`business_status ∈ FAILED/TIMED_OUT/DENIED` 且 `failure_layer ∈ TOOL/CONTENT`）按 `tool_call_id` 等稳定身份去重，保留真实失败时间（`occurred_at`）、`error_code`、`error_message`、`diagnostic`（含 `output_notice`/`output_truncated`）、`output_truncated`、`exit_code` 等字段，输出 `failures`/`last_failure`/`decisive_failure`，并与既有 finalization/task 证据合并去重；成功 Run 可有已补救历史失败，但 `decisive_failure` 必须为 null，不得伪造 primary failure；Run outcome 仍按实际状态（例如 `status=COMPLETED` + `failures=[{error_code: SKILL_STDOUT_LIMIT, output_truncated: true}]` + `decisive_failure: null`）。
   - `calls.csv`/`failures.csv`：使用已投影的 `error_code`/`error_message`/`diagnostic`；`diagnostic` 在 report/tool_calls 可见（calls.csv 展示可在 diagnostic JSON 输出，保持表头兼容）。

**接口/契约变化（FEAT-17）**

| 契约/接口 | 变化 | 说明 |
|---|---|---|
| `SkillExecutionResult.output_notice` + 完成事实 | 低层 `SandboxOutputLimit` 在 Skill 执行器映射为 `SKILL_STDOUT_LIMIT`；目录限额仍 `SANDBOX_OUTPUT_LIMIT`；新增可信完成事实（`process_completed`/`terminated_by_host` 或等价闭集）与 `profile_failure_cause` | 不改 `SandboxError.code`（底层 `SANDBOX_OUTPUT_LIMIT` 供 sandbox 契约测试）；只在 Skill 结果通知/诊断/登记资格区分 |
| 共享 `assess_skill_outputs`（agent-core Skill 层） | 纯判定 `registerable`/`remedy_eligible`/`reason`，优先级目录/路径 > 契约 > 流超限完整性；Runtime/Worker 复用 | 消除双端条件漂移；旧调用方直接迁移无兼容分支 |
| `skill_result_outcome` | 新增 `output_notice` 与 profile failure cause 入参/事实；输出准确 error_code/message/diagnostic，截断诱发 profile 失败不掩盖超限原因 | 旧调用默认 `None`，行为对无 notice 失败不变；显式契约失败保持契约语义 |
| `packages/api-kit` error_codes / `config/api-messages.yaml` | 新增 `SKILL_STDOUT_LIMIT` | 422、non-retryable、zh/en 文案“技能标准输出或错误输出超过限制”；契约错误码表与既有验收探针同步 |
| `config/agent-messages.yaml` / `failures.py` | 新增两类失败 hint | 用户可见具体可操作；不使用“联系管理员”泛化 |
| `ExecutionEvidence.diagnostic` / audit diagnostic allowlist / `ToolCallRecord` | 允许闭集 `output_notice`/`output_truncated`/`profile_failure_cause`/`result_error_code` | 不含正文/密钥；report/工具审计可见 |
| `FailureEvidence` / `FailureState` / `FailureSignal` / `ToolResult.outcome` | 新增中立失败产物引用、中立 `DeliveryFact` 与已确认补救交付集合；`update_failure_state` 调用纯判定函数 | 仅输出边界 CONTENT failure + 完整可补救产物 + 确认交付且版本匹配全部必需产物时解除 pending；保留安全 gate/未验证写证据；无新表/新查询 |
| `execution_export_view` | 一次投影 `model_calls[].scope/scope_basis`、全部 Run 汇总过滤后置调用、导出说明分类依据与限制、Console 侧 `failure_evidence` 投影 | 导出 JSON 增加字段/修正统计；旧数据不迁移；Task 口径不变 |

**契约兼容与演进**

| 契约 | 变化 | 旧调用方/旧版本兼容 | 迁移/回滚 |
|---|---|---|---|
| `ScheduleModelMaterials.pool_members[].revision` | 语义明确为凭据版本（字段名不变） | 旧 Worker 读同字段；Console 新值正确 | 回退 Console 即恢复旧值（bug），无需数据迁移 |
| `ScheduleModelMaterials.summary_model` | 完整 SnapshotModel 形状（dict）；非 AGENTIC 为 None | 旧 Worker `summary_from_snapshot` 忽略/解析为 None；升级 Worker 后生效；已受理旧快照按降级 | 无破坏 |
| `Recurrence.cron` | 只接受规范 5 段标准语法且存在合法下一槽 | 合法 5 段不受影响；存量非法数据由预检扫描观察，新 Fire 构建失败转 NEEDS_ATTENTION 可见 | 回退代码恢复旧校验；不自动改写数据 |
| `SchedulePreview` | 新增 `dependency_labels`（默认 []） | 旧 API 消费者忽略新字段 | 无破坏 |
| `ScheduleConfirmService`/HTTP | 无响应形状变化；新增 quota 参数/设置字段/读面派生状态 | 旧调用方兼容；旧版本忽略新设置字段 | 无数据结构破坏 |
| `task_schedule` 新列 | 加列（+经验证最小索引） | 旧 Worker 忽略新列（滚动期 CAS/唯一键仍防重；新 Worker 可领取未设 lease 行） | downgrade drop 列/索引 |

### 3.7 质量实现方案

#### 3.7.1 失败与副作用

| 步骤 | 失败/中断后已发生什么 | 可观察结果 | 能否重试（幂等） | 证据是否保留 | 补偿 / 恢复 |
|---|---|---|---|---|---|
| 批量领取 lease（单 SQL 短事务） | 无外部副作用；失败则无 lease | 无 lease 或旧 lease 过期 | 是（重试领取） | PG 行 lease | TTL 自动过期；其他副本可接管 |
| Console 材料准入（锁外 HTTP） | 只读查询；可能消耗 Console 资源 | 失败 `RESOLVE_UNAVAILABLE`/业务错误 | 是（ONCE 有界重试；其他下一 tick） | 无持久副作用；日志/指标 | 丢弃结果；lease 由写事务清理或 TTL 过期 |
| 预检拒绝 → 权威写事务 | 任何业务写入前判定；竞争恢复零写入退出 | 仍拒绝则 SKIPPED Fire；若已允许则不写任何 Fire/Execution/Event、保留 lease | 竞争时复用同 claim 继续准入（不丢不热循环） | 零业务写入；日志/指标 | lease 最终由正式写事务清理或过期 |
| 多槽计划写 Fire/Execution/事件（单事务，固定顺序） | 事务前无写入；提交后全部原子；**Fire 或 Execution 任一非预期唯一键冲突整体回滚**（不提交 MISFIRE 等前置条目）；**配额 advisory lock 等待期间租约可能过期** | 全部 Fire/Execution/事件/指针一致；失败回滚无半条；禁止静默关联已有 Execution；锁等待后租约过期零写入 | 唯一键/CAS 防重；冲突整体回滚重读权威状态；全部阻塞锁后最终租约复核（合并已有 SQL 取 PG 时间） | Fire/Execution/TaskEvent | 回滚后重读：确认原指针/Revision/状态/有效租约仍匹配才标 `NEEDS_ATTENTION(FIRE_CONFLICT)`；否则 superseded；租约过期丢弃并留指标 |
| 旧持有者写结果（lease 过期/被接管） | 无外部副作用；写事务未提交 | 栅栏失败丢弃；日志/`lease_lost` 指标 | 不再重试（由新持有者/下一轮处理） | 日志/指标 | 新持有者接管；租约 TTL 恢复 |
| Draft confirm 创建（单事务） | Draft 确认状态、Schedule/Revision/事件同事务；配额 advisory 锁内检查 | 失败全回滚，Draft 仍 PENDING | 幂等键重放首次响应；CAS 冲突返回版本冲突 | task_submission + Draft | 无半条 Schedule/Revision；重试安全 |
| Draft 过期落库/清理（保留循环批事务） | 单批提交；过期更新/删除 + 摘 FK | 批次计数/游标可对账；失败日志+下一轮继续 | 幂等 UPDATE/DELETE；游标推进 | 保留日志/指标；task_submission 保留响应 | 失败不回滚已提交批次；继续下一批/下一轮 |
| 维护 sweep/reclaim（leader 或 PG 降级单执行者） | 行锁内 CAS 更新终态/重排；并发失败者无写入 | 单次状态迁移与事件；指标 | 幂等（状态已变则 0） | TaskEvent/执行行 | 失败事务回滚；下一 tick 重试；租约到期可接管 |
| Agentic 摘要目标不可解析（已受理旧快照） | 无外部副作用；跳过摘要层，保留原上下文 | warning + `context_compaction_total{layer="summary"}`；主任务继续完成 | 可重试（每次压缩尝试） | 日志/指标 | 不回退主模型；新 Fire 准入已拒绝坏配置 |
| 摘要模型运行期调用失败 | 无外部副作用；压缩层降级 | 既有 `agentic_summary_call_failed`/`rejected` warning+metric；主任务继续 | 由后续压缩尝试/下一回合 | 日志/指标 | 保留原始历史（压缩失败不拖垮任务） |
| 凭据解析 409（轮换竞争） | 释放未发送预占/不占容量；不调用上游 | 重选成功或显式 `MODEL_CREDENTIAL_CHANGED`；诊断非密钥 | 轮换竞争有界重选；耗尽显式失败 | attempt 审计/NOT_SENT 证据/事件 | 既有 `_release_unsent`；新 Fire 重新受理 |
| 预览消息发布 | 同事务写 canonical 消息与（有路由时）投递入队；投递失败降级 | 用户看到带模式/内容的预览；投递失败日志/指标 | 同 `(run,draft,hash)` 重放原行 | canonical 消息/投递行 | 既有消息投递重试/降级 |
| Skill stdout/stderr 流超限（FEAT-17） | 沙箱进程溢出检测后：若自然完成（未强制终止、exit_code=0、契约通过）且输出目录收集完整 ⇒ 按共享判定登记 `OUTPUT`（artifact_id/版本返回）并可作补救；若被宿主强制终止/完整性未知或目录限额/路径违规 ⇒ 不登记、不发布 artifact，仅保留诊断；`output_notice=SKILL_STDOUT_LIMIT`（目录/路径故障优先覆盖）且 `status=FAILED`/`output_truncated=true`；工具结果/审计显示准确 error_code 与诊断；失败 attempt 被 BLOCK 防重复同参调用 | 工具结果/`calls.csv`/`failures.csv`/审计诊断显示准确原因；仅完整可证明产物可交付/可补救；不冒充成功（`FAILED` 保留、证据 PARTIAL）；目录安全拒绝优先 | 同参数不自动重试（BLOCK）；模型可换正确参数/用已完整登记产物继续；登记失败仅降级日志/指标 | 工具审计、TOOL_RESULT/OUTPUT artifact、Task/Run 事件 | 模型/用户可按错误提示改用文件输出；强制终止/损坏文件不进入交付或补救；不丢可证明完整产出文件 |
| Skill 输出边界失败后补救交付（FEAT-17） | 同一 Run 后续 `deliver_artifact` 成功交付：只有确认交付且不可变版本与失败调用产生、完整可补救的全部必需产物匹配时才解除 `failure_pending`；部分交付/同 Run 其他产物/历史产物/同路径覆盖版本/未确认交付保持 pending；解除后保留 last_failure/unverified-write/blocked attempts 安全证据；成功终态不再追加泛化失败脚注；导出 `failure_evidence` 仍保留失败事实且成功 Run `decisive_failure=null` | 用户看到成功正文+已交付文件+（如有）模型说明；未完全补救仍披露失败原因；审计/导出可查失败原因与修复动作 | 交付重放由既有 Artifact 幂等/去重保证；pending 解除幂等（按已确认版本累积） | tool audit、artifact/ARTIFACT_CREATED、finalization facts、Console 审计投影 | 仅限输出边界 CONTENT failure + 完整可补救产物全部确认交付；其它失败/安全 gate/未验证写不清除 |

#### 3.7.2 并发与一致性

| 边界（await / 事务 / 锁） | 期间什么可能变化 | 防护方式 |
|--------------------------|----------------|----------|
| Lease 领取（PG 当前时间）与长积压 drain | `moment` 固定但真实时间前进；其他副本领取；暂停/更新/取消；领取后任务排队耗租约 | claim_size=min(batch, admission_concurrency)，领取即可立即处理；lease 用 PG 当前时间计算；写事务先获行锁，再用**新语句**取锁后 PG 时间校验 `lease_until > PG_now` 及 revision/原指针/status/token 全匹配；不自动续租 |
| 同一 drain 预检拒绝后事务内已允许 | 条件翻转导致同轮再次可领取 | 固定事务顺序中权威判定在任何写入前；竞争恢复**零业务写入退出**并保留当前 lease，锁外正式准入后同 token 写事务；不释放 lease、不引入 seen |
| 并发 Fire 同用户配额 | 两个不同 Schedule 同抢最后额度；等待 `pg_advisory_xact_lock` 期间租约可能过期 | 既有 advisory 在写事务内串行；批次只读预检不参与最终判定；**取得配额锁后的最终租约复核（合并已有 SQL 取 PG 当前时间）在首次业务写入前执行**；过期零写入退出 |
| 并发确认同用户 Draft | 多个 confirm 同时创建 Schedule | 同一用户 advisory lock 在 confirm 事务内复检；失败方无写入；Draft 行锁防同 Draft 并发确认 |
| 多副本确认/更新 Draft 与 Session 行锁 | Draft→Schedule 行锁序 | 保持 Draft→Schedule；CREATE 只取 Draft→advisory；与调度 Schedule→advisory 无环 |
| 多副本维护 sweep/reclaim | 同任务被多副本选中；Redis 故障；局部网络分区；副本错峰启动/错峰 tick | Redis 正常单 leader；PG 降级执行权**跨周期保持**（非每 tick 抢放）；全故障 ≤1 执行者/周期、分区 ≤2；行锁 + 状态/lease/owner CAS 保证不重复状态迁移；专用连接 finally 解锁/失败 invalidate 不回池、不挤占业务池；协调与业务扫描指标分开 |
| 多槽计划与并发写/冲突 | 其他事务已写部分/全部 Fire 或 Execution、指针变化 | 单事务固定顺序原子写；领取锁+写锁 CAS 串行；**Fire 或 Execution 任一非预期唯一键冲突整体回滚重读**，不部分推进、不静默复用已有 Execution |
| 生命周期 pause/update/cancel 与准入中 | 行状态/revision/指针/lease 被清理 | 锁内清 lease/改状态；旧写事务 token/CAS 失败丢弃 |
| Draft 过期读/确认/清理并发 | 读派生 EXPIRED、确认并发、清理删除 | 确认事务 `_locked_draft` + `_check_state`；清理按状态/时间条件；不删 CONFIRMED；重放优先 |
| Worker 写终态 vs 调度读 blocking | 终态 CAS 与 Fire 阻断判定 | 状态/lease CAS；Fire 事务内读当前真相；不跨请求持锁 |
| Redis 故障恢复切换 | 降级 PG lock 与 Redis leader 并行 | 每 tick 先尝试 Redis；Redis 可用后 leader lease 恢复，行级 CAS 保证即使短暂双执行也不重复写 |

#### 3.7.3 性能设计

| 指标ID | 热点路径 | 目标值 | 实现方案（对比旧/备选） |
|---|---|---|---|
| NFR-PERF-01 | 正常 AGENTIC Fire | 按成功 occurrence 归一化 DB IO 不高于同负载基线，目标有实测下降 | 预检与权威 `admit_fire` 共享统计定义；预检批次级只读、不取 advisory、按分组一次聚合不按用户 N 次子查询；评估权威每日 Fire+Agentic Fire 合并查询（以 EXPLAIN/A-B 为准）；写事务不按 occurrence 重复查询 |
| NFR-PERF-01 | 同刻大批到期 drain | 有界并行；0 重复准入；跳过不发网络；端到端等待（计划触发→Execution 创建完成）不回退 | claim_size=min(batch, admission_concurrency) 单 SQL lease 领取 + 有界并行 + 预检前置 + 无 growing `seen NOT IN`；旧方案单线程串行、重复 Console 调用 |
| NFR-PERF-01 | 任务列表最近 Fire | 每 Schedule 单次索引查找，扫描量与历史无关 | `LEFT JOIN LATERAL ... LIMIT 1` + 既有唯一索引导向扫描（不新增 Fire 索引）；旧 `DISTINCT ON` 可能扫全部匹配项 |
| NFR-PERF-01 | 多副本维护空轮询与领取查询 | Redis 正常单 leader；全 Redis 故障 ≤1 执行者/维护周期、分区 ≤2；大量未来 Schedule 时领取扫描有界 | Redis leader + PG 降级执行权跨周期持有（错峰 tick 不放大扫描次数）；协调与业务扫描指标分开；领取查询含空 revision OR 条件先以 S-11 EXPLAIN 验证，退化则拆分查询而非盲目加索引 |
| NFR-PERF-02 | Draft 清理/读取 | 读面 1 查询无额外往返；清理 O(batch) | 单查询派生过期状态；清理先验索引，按需最小 partial index |
| NFR-REL-01 | Fire 写事务 | 单事务锁时短 | 准入/渠道/工作日在锁外；事务内只做锁定复核/原子插入/事件/指针 |

量级与测量：并发准入度由 `scheduler_admission_concurrency` 配置；以 `schedule_due_lag_seconds`、延迟桶族（`schedule_admission_duration_seconds_*`）与 S-11 的基线 A/B 验证；所有数字以实测为准，不预设未经验证的性能结论（尤其索引计划与正常路径 DB IO）。

#### 3.7.4 可靠性设计

| 风险ID | 失效模式 | 影响 | 应对措施 | 验证场景 |
|---|---|---|---|---|
| RISK-01 | Worker 在 claim 后、写 Fire 前崩溃 | occurrence 暂未处理 | lease TTL 过期后接管；无半条 Fire/Execution | E-04 |
| RISK-02 | 写事务栅栏不满足（lease 过期/被接管/生命周期改动） | 旧副本丢弃结果 | 全栅栏（status/revision/原指针/token/lease_until>now）；生命周期清 lease | E-04/E-03 |
| RISK-03 | 预检与写事务判定翻转 | 误跳过/多一次网络/写半条 | 固定事务顺序：权威判定在任何业务写入前；竞争恢复零业务写入退出、保留 lease、正式准入后写；指标 `precheck_raced` | E-06 |
| RISK-04 | 多槽计划部分冲突（Fire 或 Execution） | 丢尚未处理的合法槽、重复计数或静默关联已有 Execution | 固定顺序整计划原子事务；Fire/Execution 任一非预期唯一键冲突整体回滚重读；仅原指针/Revision/状态/有效租约仍匹配才标 FIRE_CONFLICT；禁止静默关联旧 Execution | S-05/B-01 |
| RISK-05 | Redis/leader 不可用或局部分区 | 旧执行不回收/期限不收尾 → 阻断后续；错峰 tick 致每周期多次扫描 | Redis 单 leader + PG 降级执行权**跨维护周期保持**（Redis 恢复/退出释放）；全故障 ≤1/周期、分区 ≤2/周期；行锁/CAS 防重复迁移；专用连接安全释放不挤占业务池；保留清理仍 leader-only | E-05/S-11 |
| RISK-11 | 批量领取过多/租约预算不足/配额锁等待过租约 | 排队或锁等待耗租约、重复准入/结果丢弃 | claim_size=min(batch, admission_concurrency)；动态补充只领空闲许可；租约预算覆盖全流程并配置校验；Schedule 行锁后及**全部阻塞锁（含配额 advisory lock）后、首次写入前**最终租约复核（合并已有 SQL 取 PG 时间）；不自动续租 | S-11/E-04 |
| RISK-12 | 领取 OR 条件破坏索引使用 | 空轮询/领取扫描放大 | S-11 独立场景用大量未来 Schedule + 少量到期验证扫描/Buffer/耗时；退化则拆分查询或仅凭 EXPLAIN 证据加最小索引 | S-11 |
| RISK-13 | 权威配额查询合并后 JOIN 成本更高 | 正常路径变慢 | 以 EXPLAIN ANALYZE + 同负载 A/B 决定是否合并；不优则保留原 3 查询 | S-11 |
| RISK-06 | 摘要模型不可解析（旧快照） | 可选优化失效 | 保留原上下文跳过摘要 + warning/metric，不终止、不回退主模型；新 Fire 准入拒绝 | E-02 |
| RISK-07 | 6 段/随机/无合法日期 cron 存量数据 | 新 Fire 构建失败转 NEEDS_ATTENTION 可见 | 上线前 SQL 扫描存量；失败可见告警；用户更新 Revision 后 resume | S-04/E-03 |
| RISK-08 | 新增设置/迁移导致 Console/Worker 配置不一致 | 设置文档解析失败/缺失 | 先 contracts+Console catalog 发布（字段默认值兼容旧文档），再升级 Worker；配置清单测试同步 | S-09 |
| RISK-09 | 预览卡片长度/转义/泄漏 | 用户看不到关键信息或泄露内部标识 | 固定上限截断 + markdown 转义 + `scan_draft_secrets` + 仅展示业务名称；泄露测试 | B-02/S-08 |
| RISK-10 | 性能门禁未达标/索引计划变化 | 正常路径 DB IO 回退 | S-11 同环境基线 A/B；索引以 EXPLAIN 为准；不达标不验收 | S-11 |
| RISK-14 | stdout 超限与输出目录限额继续混用或错误码折叠 | 用户/运维误判为业务技能失败；排查失败 | 拆分 `SKILL_STDOUT_LIMIT`/`SANDBOX_OUTPUT_LIMIT`，错误码目录/契约/消息/hint/审计诊断同步；回归测试断言 calls/failures/report | S-12/E-07/B-02 |
| RISK-15 | 输出边界 pending 解除规则过宽 | 隐藏真正未解决的写/交付失败 | 只对 `failure_layer=CONTENT` 且 code 为输出边界码、仅成功 `deliver_artifact` 解除；保留技术证据；既有 gate/未验证写测试回归 | S-12 |
| RISK-16 | 导出过滤后置模型调用误排 Run 内调用/隐藏事件 | 统计失真或丢失排查信息 | 以 Run `end_time` 边界并按 `scope` 显式区分，`model_calls` 仍列全量；边界测试覆盖相等时间/无结束时间/后置调用 | S-12 |
| RISK-17 | 改造前真实基线缺失但 TASK-001 仅凭合成单测通过 | 失去对照环境，性能门禁失效 | TASK-001 声明测试包含真实基线完整性校验（存在/可解析/三负载/正常跳过分开/PG 指标+EXPLAIN+环境版本/源码摘要/合成或缺失非零退出）；TASK-001 阻塞所有生产代码修改；TASK-017 复用同一校验 | S-11/TASK-001 |
| RISK-18 | 真实 DB 集成测试因缺 DATABASE_URL/缺表被 `pytest.skip` 静默通过 | 未完成并发/DB 验证却标 done | 必测 DB 套件经显式 wrapper/校验器运行并核对 executed/failed/skipped；缺 DB/迁移/skip >0 视为 ENV_BLOCKED 阻塞完成；复用验收隔离机制、不改全局 pytest 默认行为；TASK-016/017 落证据 | E-03/E-04/E-05/E-06/S-11 |

#### 3.7.5 安全性设计

| 指标ID | 验收标准 | 实现方案 |
|---|---|---|
| NFR-SEC-01 | 快照/预览/日志/指标/错误消息不含密钥、凭据明文、Prompt 正文；不向用户预览泄露 UUID/内部工具标识 | 沿用 `_reject_secret_keys` 快照校验与 `scan_draft_secrets`；新增诊断只输出 deployment/credential UUID 与 revision 数字（仅日志/内部 API data，不进入用户预览）；日志 extra 字段白名单；指标 label 闭集无 UUID/正文；预览依赖展示业务名称/数量；截断转义 |
| RULE 级 | 跨租户/跨用户不越权：配额锁按 tenant+owner；Draft/Schedule 查询带 tenant/owner；route 解析按 tenant | 所有新增 SQL 带 `tenant_id` 谓词；claim/写事务复核 tenant/schedule；确认配额用 `draft.owner_user_id`；测试覆盖跨租户/跨用户（既有 owner 门控回归） |

#### 3.7.6 可观测性设计

| 场景 | 实现方案 |
|---|---|
| 监控指标 | 复用 `scheduled_fire_total{status}`、`schedule_fire_skipped_total{reason}`、`schedule_admission_failed_total{reason}`、`schedule_due_lag_seconds`、`schedule_active_count`、`schedule_needs_attention_count`；新增 `schedule_admission_total{status}`、`schedule_fire_lease_lost_total`、`schedule_invalid_state_total{reason}`、`schedule_precheck_raced_total`、`schedule_fire_claim_total{outcome}`、延迟桶族 `schedule_admission_duration_seconds`（复用 runtime `record_latency` 的 `_le_<bound>/_sum/_count` 语义，支持 P95/P99；抽取共享 helper 或同口径实现，非最近值 Gauge）；全部登记 `metrics.py` CATALOG |
| 日志 | 结构化 event：`schedule_fire_claimed`、`schedule_fire_superseded`、`schedule_fire_lease_lost`、`schedule_invalid_state`、`schedule_precheck_raced`、`schedule_fire_misfire`（含 entries/slots_consumed/missed_count/DST gap）、`schedule_admission_failed`（含 admission_error_code/permanent）、凭据失败含非密钥版本诊断；带 tenant/schedule/fire/execution 非密钥 ID 与 trace_id；摘要降级 warning 含原因 |
| 链路追踪 | 沿用 `context_scope`（task_id/schedule_id/trace_id）；准入 HTTP 保留 trace 头 |

---

## 4. 部署与运维

### 4.1 部署架构

| 环境 | 配置 | 实例数 | 用途 |
|------|------|--------|------|
| prod | 4 Pod × `WORKER_EXECUTION_CONCURRENCY=8`（不变）；新增可选 `SCHEDULER_ADMISSION_CONCURRENCY` / `SCHEDULER_FIRE_LEASE_SEC` | 4 Worker / 1 Console / 8 Runtime（沿用） | 本需求不改变副本拓扑；准入并行度是单进程内配置 |

### 4.2 发布与回滚

| 阶段 | 范围 | 进入条件 | 回滚条件 |
|---|---|---|---|
| 1 迁移 | 执行 `0071`（加 lease 列；索引仅按 EXPLAIN 验证结果决定） | 旧版本可继续运行（新列可空） | 回退应用后可 drop 列/索引；不丢业务数据 |
| 2 Console | 发布准入材料/API-09 诊断/设置 catalog | 与旧 Worker 兼容（pool 字段名不变；summary_model 旧 Worker 忽略多余字段；读面派生 EXPIRED 为既有枚举值） | 回退镜像 |
| 3 Runtime | 发布 authoring CRON 校验 + 预览渲染 + 新设置默认 | 与 Worker 契约兼容（`dependency_labels` 默认空） | 回退镜像 |
| 4 Worker | 滚动发布 Worker（新旧并存时旧 Worker 不写 lease，可能短暂重复准入，但写事务 CAS/唯一键仍防重；建议先退旧 Pod） | 新列已迁移、Console/Runtime 已就绪 | 回退镜像；保留新增列无副作用 |

回滚影响：完整回滚后行为回到旧版（重新出现已修缺陷）；迁移 downgrade 在确认无新版本进程后执行。

### 4.3 监控告警

| 指标 | 阈值（由运维按基线配置，不写死代码） | 级别 | 处理 |
|---|---|---|---|
| `schedule_needs_attention_count` | 非零持续 | P2 | 查看 `attention_reason` 修复依赖/Revision/FIRE_CONFLICT |
| `schedule_admission_failed_total{reason}` | 任一 reason 突增 | P1 | 查 Console 材料/依赖 |
| `schedule_invalid_state_total{reason}` | 非零 | P1 | 检查坏 Schedule/Revision，修复后 resume |
| `schedule_fire_lease_lost_total` | 持续增长 | P2 | 检查 `scheduler_fire_lease_sec`、Console 延迟、时钟/PG 负载 |
| `schedule_admission_duration_seconds` P95/P99 | 超预算 | P2 | 检查准入并发/Console 延迟/副本负载 |
| `schedule_due_lag_seconds` | 超过 grace 风险 | P2 | 检查准入并发/Console 延迟/副本负载 |
| `schedule_fire_skipped_total{reason="QUOTA"}` | 特定用户突增 | P2 | 调整平台配额或拆任务（业务确认） |

### 4.4 数据迁移

| 阶段 | 操作 | 验证方法 |
|---|---|---|
| 1 | 应用 0071 加 `fire_lease_owner/fire_lease_until`；索引仅当 EXPLAIN 证明需要时在同迁移或后续最小迁移加入 | alembic upgrade head；`\d task.task_schedule`；升级/降级再升级测试 |
| 2 | 只读预检：存量 `task_schedule_revision` 的 CRON 是否满足新词法/可计算下一槽；ACTIVE `current_revision_id IS NULL` 行数；Draft 过期/终态规模 | SQL 统计（不阻塞启动，结果作为灰度观察/修复清单） |
| 3 | 部署 Console/Runtime/Worker；观察指标、Fire 台账与 S-11 性能门禁 | 指标/日志 + 基线 A/B + 场景验收 |

---

## 5. 风险与依赖

### 5.1 项目依赖

| 依赖模块/团队 | 依赖内容 | 状态 | 风险等级 |
|---|---|---|---|
| Console Platform | `ScheduleResolveService`/API-09/设置 catalog | 同步开发 | 高 |
| Agent Worker | 调度/确认/读取/保留/指标/迁移/leader 降级 helper | 同步开发 | 高 |
| Agent Runtime | authoring CRON、预览渲染、i18n | 同步开发 | 中 |
| Contracts/Common | 校验/设置字段/SharedSettings/LeaderLease 状态 | 同步开发 | 中 |
| Frontend/settings i18n | 新设置字段文案（仅 i18n 词条） | 同步更新 | 低 |

### 5.2 风险识别

| 风险ID | 类型 | 描述 | 概率 | 影响 | 应对措施 | 验证场景 |
|---|---|---|---|---|---|---|
| RISK-01 | 并发 | lease TTL 小于 Console 慢请求/GC，导致重复准入/写失败 | 中 | Console 负载、重领 | TTL >= HTTP 超时+余量配置校验；写事务全栅栏；指标观测 | E-04 |
| RISK-02 | 业务口径 | OQ-01 已定案为“执行窗口内最近合法槽、其余聚合记账”；若评审改变口径需改 plan 分区 | 低 | 台账/验收口径 | 纯函数测试锁定公式；文档记录备选影响面 | B-01 |
| RISK-03 | 兼容 | 6 段/随机/非法 cron 存量数据上线后被转 NEEDS_ATTENTION | 低 | 存量任务停摆 | 上线前 SQL 扫描；可见告警；用户更新 Revision 后 resume | S-04/E-03 |
| RISK-04 | 性能 | 1000 同刻到期并行准入放大 Console/DB 压力；正常路径批次预检增加 IO | 中 | 延迟/IO 抖动 | 有界并发可配、批次只读预检、S-11 基线 A/B 量化；不达标回退参数/方案 | S-07/S-11 |
| RISK-05 | 一致性 | 多槽计划冲突处理不当导致丢槽/重复计数 | 中 | 计划槽账实不符 | 整计划原子写 + 冲突回滚重读 + 枚举截断 + 纯函数恒等式测试 | S-05/B-01 |
| RISK-06 | 数据 | Draft 清理误删幂等/审计引用；新增索引写放大 | 低 | 重放失效/FK 失败/写放大 | 只删终态非 CONFIRMED 且超期；先摘 `task_submission.schedule_draft_id`；索引先 EXPLAIN 再决定 | S-09 |
| RISK-07 | 可用性 | PG advisory 降级锁连接丢失/阻塞 | 低 | 维护循环单 tick 跳过 | 使用 `pg_try_advisory_lock` 不阻塞；连接断开自动释放；行锁/CAS 兜底 | E-05 |

### 5.3 未决问题（已按评审定案）

| 问题 | 结论 | 是否阻塞实现 | Owner |
|---|---|---|---|
| OQ-01 Misfire | **已定案**：执行窗口内（`[now-grace, now]`）最近一次合法槽；其余已到期槽聚合为 MISFIRE 记账；DST gap 只计计划槽与独立事件，不计入 missed_count；恒等式 `occurrence_count 增量 = Fire 覆盖首槽数 + missed_count 总和 + DST gap 槽数`；工作日仅作用于已到期槽 | 否 | 产品/设计（评审已确认） |
| OQ-02 WAITING 状态 | **已定案**：保持阻断 `SKIP_IF_RUNNING` 与占 Schedule 并发槽，避免同一任务重叠执行 | 否 | 产品/设计 |
| OQ-03 并发配额耗尽 | **已定案**：保持 `SKIPPED(QUOTA)`，不引入排队机制 | 否 | 产品/设计 |
| OQ-04 无模型依赖快照 | **已定案**：保留 `SnapshotModel` 必填与必要身份，SKILL/REMINDER 不查模型池/凭据/摘要，删除无消费方查询 | 否 | 技术负责人 |
| OQ-05 租户公平调度 | **已定案**：本次不扩展新的公平调度算法 | 否 | 产品/运维 |
| OQ-06 Draft 保留期 | **已定案**：使用现有平台设置体系统一管理，新增 `max_draft_history_days`（Console catalog/i18n 同步） | 否 | 产品/运维 |
| 实现前验证项 | 实现前先采集当前版本同环境基线；存量非法 CRON/空 revision 数据量；S-11 含领取查询计划（大量未来 Schedule + 少量到期 + 少量坏 Revision）、权威配额合并查询 EXPLAIN、索引验证；性能门禁为完成硬条件，不阻塞设计但阻塞验收 | 否（验证项） | 开发/测试 |

---

## 6. 需求追溯矩阵

| 用户故事 | 功能ID | 接口/函数 | 场景ID | 测试层级 | 执行方式 | 说明/负责 |
|---|---|---|---|---|---|---|
| US-01 | FEAT-01 | Console `resolve_service` / API-09 data / Worker `CapacityModelPool` | S-13, E-01, S-01 | integration + contract | auto + manual | Console/Worker |
| US-01 | FEAT-02 | Console `_summary_model` / Worker `_compactor`（降级） | S-01, E-02 | integration | auto + manual | Console/Worker |
| US-02 | FEAT-03 | Console `_model_materials`（SKILL/REMINDER 仅身份） | S-02 | integration | auto + manual | Console |
| US-02 | FEAT-04 | `ScheduleConfirmService.confirm` / `ensure_schedule_capacity` | S-03 | integration（真实 PG 并发） | auto + manual | Worker |
| US-03 | FEAT-05 | `validate_cron_expression` / `Recurrence` / authoring / `build_rule` | S-04 | contract + unit | auto | Contracts/Worker/Runtime |
| US-03 | FEAT-06 | `plan_occurrence`（统一 entries/枚举截断）/ 原子 `write_fire` | S-05, B-01 | unit + integration | auto + manual | Worker |
| US-03 | FEAT-07 | `plan_occurrence`（到期槽 workday）/ `write_fire` / scheduler | S-05, B-01 | unit + integration | auto + manual | Worker |
| US-01 | FEAT-08 | Revision 关联渠道读取 / `admission_request_from_revision` | S-06 | integration | auto + manual | Worker |
| US-06 | FEAT-09 | 批次只读预检 / 竞争复用 claim / `write_fire` | E-06, S-07, S-11 | integration | auto + manual | Worker |
| US-04 | FEAT-10 | lease 列/单 SQL 领取/全栅栏/坏行含空 revision/计划冲突 | E-03, E-04, S-11 | integration（多副本/并发） | auto + manual | Worker |
| US-04 | FEAT-11 | Redis leader + PG advisory 降级 helper | E-05, S-11 | integration（故障注入） | auto + manual | Worker/Common |
| US-05 | FEAT-12 | `render_schedule_draft_preview` / `dependency_labels` / messages | S-08, B-02 | unit + 消息契约 | auto + manual | Runtime/Contracts |
| US-05 | FEAT-13 | 单查询派生状态 / retention draft 流 / 设置 | S-09, S-11 | integration | auto + manual | Worker/Contracts/Console |
| US-06 | FEAT-14 | 并行准入 / 单 SQL 领取 / 配置项 | S-07, S-11 | integration + 基线 A/B | auto + manual | Worker |
| US-04 | FEAT-15 | `_last_fires` LATERAL + 既有唯一索引 | S-10, S-11 | integration + EXPLAIN | auto + manual | Worker/PG |
| US-07 | FEAT-16 | 指标/延迟桶/日志/API-09 data/错误消息 | B-02, E-01, S-11 | unit + integration | auto + manual | Worker/Console |
| US-08 | FEAT-17 | `sandbox/runner.py`+`spec.py`/`skill/outputs.py`+`sandboxed.py`+`result_profiles.py`/`outcome.py`/`agent/failure.py`/`failures.py`/Runtime `skill_tools`+`attachments/tools`+finalization/Worker `agentic_skills`+`skill_outputs`/Console `execution_export_view`/错误码消息 | S-12, E-07, B-02 | unit + integration（真实工件/审计/导出/真实 PG 严门禁） | auto + manual | Core/Runtime/Worker/Console |

---

## Spec Compliance Matrix

| Spec/Rule | 设计影响 | 设计落点 | 验收场景 | 状态/N/A 理由 |
|-----------|---------|---------|---------|----------------|
| `time/harness-time#RULE-time-001` | 保留本地计划槽/DST/不伪造 Fire；misfire/工作日计数与结束条件一致；多槽枚举截断 | §3.6 FEAT-06/07、§3.4 INV-07/08 | S-04, S-05, B-01 | applied |
| `time/harness-time#RULE-001` | Draft 默认时区来源不变；预览展示时区 | §3.6 FEAT-12 | S-08 | applied |
| `time/harness-time#RULE-002` | 调度 occurrence 用固定 moment；租约领取/过期/写复核用 PG 当前时间；不混用 | §3.6 FEAT-10、INV-11 | E-04, E-05 | applied |
| `worker/harness-worker#RULE-worker-001` | PostgreSQL 为唯一权威；锁外准入锁内 CAS；唯一 Fire/Execution；lease/epoch 栅栏；全局锁序；deadline 执行；多槽计划原子 | §3.4、§3.6 FEAT-06/08/09/10/11、§3.7.1/3.7.2 | S-05, S-06, S-07, E-03/E-04/E-05/E-06 | applied |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 完整非密钥快照（模型池+摘要模型+技能/工具/记忆），大小上限拒绝；摘要不可用时按压缩降级原则不拖垮任务 | §3.6 FEAT-01/02/03、§3.4 INV-01~03 | S-01, S-02, E-02 | applied |
| `snapshot/harness-snapshot#RULE-001` | 上下文压缩失败保留原历史并记录可观测降级，不能使主执行失败；恢复不重解析当前定义 | FEAT-02 摘要不可解析降级、FEAT-17 输出边界失败不拖垮主任务 | S-01, E-02, S-12 | applied |
| `model/harness-model#RULE-model-001` | 模型调用 OPENAI 兼容；Agent 显式 model_id；无默认模型回退；摘要不回退主模型 | FEAT-01/02/03 | S-01, S-02, E-02 | applied |
| `secret/harness-secret#RULE-secret-001` | 密钥不进日志/审计/Snapshot/Prompt/响应；诊断仅非密钥标识；预览不暴露内部标识 | §3.7.5、FEAT-12/16 | B-02, S-08, E-01 | applied |
| `persistence/harness-data#RULE-data-001` | 新列/最小索引/保留清理遵循标准列、部分索引与删除语义；引用只摘不删（task_submission） | §3.5 迁移、§3.6 FEAT-13/15 | S-09, S-10 | applied |
| `api/harness-api#RULE-api-002` | Draft/Confirm 幂等重放优先于状态；新增内部错误 data 不破坏封套；固定文案走消息目录 | §3.6 FEAT-13/12、§3.7.1 | S-09, S-03, S-08 | applied |
| `test/harness-test#RULE-test-001` | 关键流程真实 PG/并发集成测试；纯函数边界；性能门禁复用既有基线工具；场景人工执行 | §2.5.3/2.5.4、§6 追溯矩阵 | 全部 S/E/B（含 S-11/S-12/E-07） | applied |
| `artifact/harness-skill#RULE-006` | 执行事实与业务结论分离；受信 profile 才可将非零退出判为已完成业务结果 | FEAT-17 输出边界通知/错误码分类与诊断（stdout 超限保持 FAILED/不得冒充成功） | S-12/E-07/B-02 | applied |
| `artifact/harness-skill#RULE-012` | Skill 过程状态/原始响应/临时文件不得写入 `SKILL_OUTPUT_DIR`，只放交付物 | FEAT-17 stdout 超限后仅登记 `SKILL_OUTPUT_DIR` 内真实交付物；具体 Skill 修复在生产侧 | S-12/E-07 | applied |
| `artifact/harness-skill#RULE-014` | Skill 输出路径从受信 workspace 根校验、拒绝 symlink；登记复用已校验路径 | FEAT-17 登记 stdout-limit 产物仍复用受控输出收集/登记，不绕过路径校验 | E-07 | applied |
| `artifact/harness-skill#RULE-018` | 共享工作区输出按可信归属/尝试/租约定位并发布不可变版本 | FEAT-17 Runtime/Worker 输出登记一致性与交付事实 | S-12/E-07 | applied |
| `artifact/harness-skill#RULE-019`（本需求 Spec Delta 新增） | 输出流超限/目录限额/路径安全拒绝分别处理；只有正常退出或流超限但可信完成事实证明完整且契约通过时输出才可登记并作为补救证据，目录限额/路径违规始终优先拒绝；交付补救仅认可确认交付失败调用产生、版本匹配且覆盖全部必需产物的不可变产物；导出区分 Run 执行期与后置调用 | FEAT-17 完整实现与测试/场景 | S-12/E-07/B-02 | planned |

---

## 附录：术语表

| 术语 | 定义 |
|------|------|
| Fire | 一次计划 occurrence 的台账，唯一 `(tenant, schedule, scheduled_at)` |
| Execution | 一次 Task 执行，绑定 Fire/Schedule revision 与不可变 Snapshot |
| Admission | Fire 时解析依赖并冻结 Snapshot 的过程（锁外），写 Fire/Execution 在锁内事务 |
| Lease（调度准入租约） | `task_schedule.fire_lease_owner/until`，多副本调度去重与崩溃恢复栅栏 |
| OccurrencePlan | 纯函数计算的本地计划槽分区（entries + DST gap + next/end），统一计数事实源 |
| PlanEntry | 一次 Fire 台账条目：FIRE/MISFIRE/NON_WORKDAY/CALENDAR_UNAVAILABLE，含首槽与聚合 missed_count |
| MISFIRE | 超过 grace 宽限期的错过区间聚合跳过台账 |
| Slot（本地计划槽） | Recurrence 在 IANA 本地壁钟上的计划时刻；分 NORMAL/GAP/FOLD |
| Workday skip | `workday_only` 下到期非工作日/日历不可用的跳过台账 |
| Snapshot v4 | 定时任务执行前冻结的完整非密钥材料 |
| Draft | 确认前唯一配置载体，确认后生成 Schedule+Revision |
| 性能门禁 | 复用 runtime-pg-io-reduction 基线采集/对比的量化验收项（§2.5.3） |

---

*文档结束*
