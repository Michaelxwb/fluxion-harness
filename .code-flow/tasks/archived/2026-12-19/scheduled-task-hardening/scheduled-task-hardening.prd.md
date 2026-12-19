# PRD: 定时任务健壮性修复

> **文档编号**: PRD-2026-12-19-01
> **文档版本**: v0.2
> **创建日期**: 2026-12-19
> **产品负责人**: 待定
> **状态**: 草稿

**评审边界说明**:
- **需求基线**: 第 2-8 章 → 通过后锁定
- **设计输入**: 第 3-8 章 → 为 `cf-task:align` 提供 US / FEAT / NFR / 范围 / Spec refs

**ID 体系**: US（用户故事）、FEAT（功能）、NFR（非功能指标）、Spec/Rule（已有规范引用）

---

## 1. 文档控制

### 1.1 责任人

| 角色 | 姓名 | 职责范围 |
|------|------|---------|
| 产品经理 | 待定 | 需求定义、业务验收 |
| 开发负责人 | 待定 | 技术方案确认 |

### 1.2 修订历史

| 版本 | 日期 | 作者 | 变更描述 |
|------|------|------|---------|
| v0.1 | 2026-12-19 | — | 初始草稿：汇总线上故障与定时任务代码审查发现 |
| v0.2 | 2026-12-19 | — | 补充 Run `3c3258ae-7d8e-428a-a2c4-be738440b90a` 复盘发现的平台侧 Skill 输出边界/产物登记/终态失败口径/导出统计问题（US-08、FEAT-17）；Skill 脚本自身的 stdout 输出问题由生产侧单独修复 |

---

## 2. 背景与目标

### 2.1 问题陈述

2026-12-18 线上定时任务 `1021916e-f7ec-4d5f-85c6-5693d05ea96d` 在第一次模型调用前以 `MODEL_CREDENTIAL_CHANGED` 终态失败。复盘确认这不是凭据轮换竞态，而是定时任务链路的一组确定性缺陷；随后对 scheduled-task-v2 全链路（Console 准入材料、Worker 调度/准入/执行/投递/读取）的审查又发现同类与相邻问题，覆盖正确性、配额、时区口径、可观测性与大突发吞吐。

| 维度 | 内容 |
|------|------|
| **问题描述** | 1）定时 AGENTIC 快照把 `ModelDeployment.revision` 当作凭据版本冻结，凭据或成员任一方更新后必报 `MODEL_CREDENTIAL_CHANGED`；2）定时 AGENTIC 的 `summary_model` 快照缺少可解析的成员材料，摘要模型层静默不生效；3）SKILL 准入被模型 enabled/凭据硬耦合；4）Schedule 数量配额在 Draft 创建后、确认时可被批量/并发绕过；5）CRON 6 段表达式与别名被 API-01 接受且语义漂移；6）Misfire 边界窗口的已到期计划槽既未执行也未计入 missed/slots；7）`workday_only` 只对 FIRE 判定，MISFIRE 绕过日历；8）Fire 路径的投递能力校验实际失效；9）注定 `SKIPPED(QUOTA/OVERLAP)` 的 occurrence 仍先做完整网络 Admission；10）多副本对同一条 due Schedule 重复 Admission；11）坏 Revision/非法 recurrence 的 Schedule 不推进、不告警、可能长期占住队头；12）leader-only 维护循环在 Redis leader 不可用时停摆，残留非终态执行会持续阻断后续 Fire；13）`WAITING_EXTERNAL/WAITING_HUMAN` 同时占并发槽并阻断 `SKIP_IF_RUNNING`（待产品确认）；14）进程槽位/补充顺序无租户公平性；15）列表页最近 Fire 查询无界扫描全部历史；16）Draft 过期状态永不落库且不清理；17）聊天确认预览未显式展示内部模式与执行内容，语义性误识别不易被发现；18）**平台侧 Skill 输出边界/失败收尾口径缺陷（Run `3c3258ae-7d8e-428a-a2c4-be738440b90a` 复盘）**：沙箱 stdout 超限与输出目录超限共用 `SANDBOX_OUTPUT_LIMIT` 且被折叠成普通 `SKILL_EXECUTION_FAILED/CONTENT`，审计/提示看不到真实原因；stdout 超限时 `SKILL_OUTPUT_DIR` 已完整产出的文件因 `output_notice != None` 被跳过登记，只能靠模型自行用 workspace shell 校验后 `deliver_artifact` 补救；补救成功后 `failure_pending` 仍未解除，Run 成功收尾却被追加“技能执行失败/请联系管理员”的矛盾脚注；导出包 `model_calls`/延迟统计混入 Run 结束后的记忆整理模型调用，`failure_evidence` 为空且缺少 `output_notice` 诊断 |
| **当前替代方案** | 定时任务按每次 Fire 现解析依赖、现建 Execution/Snapshot（该语义需保留，不做提前批量生成）；上述缺陷目前无兜底，只能依赖人工发现后重建 Schedule 或修正配置 |
| **触发原因** | 线上 `MODEL_CREDENTIAL_CHANGED` 故障复盘 + scheduled-task-v2 定时任务全链路代码审查 |

**关键证据（代码/验证）**

| 问题 | 证据位置 | 性质 |
|---|---|---|
| 池成员版本字段取错 | `console resolve_service.py:373` vs `runtime_credentials.py:125`；worker `agentic/model.py:90-103,214` | 线上故障根因，已确认 |
| 摘要模型不可解析 | `resolve_service.py:408-421` 只冻 `{id,revision,model_id}`；`agentic/model.py:157-170` 空池返回 None；`run.py:624-636` 摘要层不建 | 实测 `summary_from_snapshot -> None` |
| SKILL 硬依赖模型 | `resolve_service.py:388-392` 对非 REMINDER 一律要求 enabled + 可执行凭据 | 与设计 §2.3.3/§3.5.5 不符 |
| Schedule 配额绕过 | `ensure_schedule_capacity` 仅在 `schedule_drafts.py:903`；`schedule_confirm.py:424-470` 无复检 | 代码确认 |
| CRON 6 段/accepted | `contracts/scheduling.py:75-101`、`recurrence.py:127-150`；authoring 单独校验 5 段（`schedule_authoring.py:349`） | 实测 6 段被接受且语义不同 |
| Misfire 计数缺口 | `recurrence.py:266-290`；实测每分钟 cron 7 个槽只计 7（应 8，边界槽丢失） | 实测确认 |
| 投递能力 Fire 未校验 | `schedule_admission.py:175-177,207-217,641-642`、`admission_request_from_revision` 从不设置 `delivery_channel` | 代码确认 |
| 串行/重复准入 | `scheduler/service.py:183,286-327,441-452`；`fire.py:293-352` | 代码确认 |
| 坏行热循环 | `scheduler/service.py:425-440` | 代码确认 |
| Leader 不对称 | `scheduler/service.py:183`（fire 无 leader）vs `:207`（sweep 有 leader）；`fire.py:82-88` 阻断集 | 代码确认 |
| 列表页无界查询 | `schedule_read.py:417-436` 无 LIMIT/DISTINCT | 代码确认 |
| Draft 过期不落库 | `schedule_drafts.py:826` 仍返回 PENDING；无 EXPIRED 写入点；retention 不清理 Draft | 代码确认 |
| 预览缺模式/内容 | `schedule_draft_events.py:152-172` 未渲染 `what`/模式 | 代码确认 |
| Skill stdout 超限与产物/收尾缺陷 | 成功 Run `3c3258ae-…` 导出包：`execute(gptrawlog)` 结果为 `SKILL_EXECUTION_FAILED`/`output_truncated=true`/`exit_code=0`，`TOOL_RESULT` preview 显示 `output_notice=SANDBOX_OUTPUT_LIMIT` 且 `outputs[].artifact_id=null`；`sandbox/spec.py:36` 64KiB 上限；`sandbox/runner.py:355-390`；`sandboxed.py:236-241,409-446`；`skill_tools.py:1231-1251` 跳过输出登记；`outcome.py:537-610` 折叠错误码；`render.py:90-110`/`run_service.py:4499-4535` 追加失败脚注；`execution_export_view.py:140-150,376-392,630-657` 导出统计/失败证据 | 生产复盘确认（Skill 脚本自身 stdout 输出问题由生产侧单独修复） |

### 2.2 目标与价值

| 维度 | 内容 |
|------|------|
| **核心目标** | 修复定时任务链路的确定性缺陷与口径不一致，保证“到期必台账、失败可见、配置与依赖按真相执行、配额不可绕过、用户体验可预判”，同时保留每次 Fire 现准入的语义 |
| **预期价值** | 消除线上同类误失败与静默降级；降低大突发调度浪费与运维排查成本；让模式/内容在确认前可核对 |

**成功指标**

| 指标 | 当前值 | 目标值 | 衡量方式 |
|------|--------|--------|----------|
| 凭据/成员版本不匹配导致的定时 AGENTIC 误失败 | 线上已发生 | 0（真实轮换竞争仍需正确返回并安全处置） | 回归测试 + 线上指标 |
| 配置了摘要模型的定时 AGENTIC 实际调用摘要层 | 恒不生效 | 配置生效；不可用时显式可见 | 集成测试 + 指标/日志 |
| 计划槽账实一致（Fire 历史 + missed_count + occurrence_count） | misfire 边界丢失 | 每个本地计划槽恰好记账一次 | 纯函数/集成测试 |
| 同刻大批到期任务的调度等待 | 串行准入、可重复 | 有界并行、无重复准入；跳过路径不解析材料 | 压测/集成测试与指标 |
| Schedule 配额绕过 | 可绕过 | 不可绕过（确认边界复检+锁） | 并发/批量确认测试 |
| Skill stdout 超限的误报与补救成本 | 误报为业务技能失败、文件不登记、终态矛盾提示 | 原因准确可见、合法产物自动登记、补救后无矛盾失败脚注 | 集成测试 + 场景 S-12/E-07 |
| 导出 Run 模型调用统计被后置任务污染 | 8 次/28168ms（含 4866ms 记忆整理） | 主 Run 统计仅计 Run 内调用，后置调用单独标注/列出 | 导出报告断言 + 场景 S-12 |

---

## 3. 用户与场景

### 3.1 目标用户

| 维度 | 内容 |
|------|------|
| **用户画像** | 使用自然语言创建/管理定时任务的业务用户（企微/WebChat/外部平台）；平台与运维管理员（查看任务中心、触发失败与配额/容量运维） |
| **使用场景** | 按客户拆分值守日报的 SKILL 定时、含模型总结/分析的 AGENTIC 定时、固定文本提醒 REMINDER；早晚高峰同刻大量任务到期；管理员排查 `NEEDS_ATTENTION` 与历史台账 |

### 3.2 用户故事

| 编号 | 用户故事 | 优先级 |
|------|---------|--------|
| US-01 | 作为定时任务用户，我希望配置好的模型池/凭据变更或摘要模型配置不会让下一次计划无谓失败或静默不生效，以便任务按时产出 | P0 |
| US-02 | 作为使用固定 Skill 定时（按客户/参数拆分）的用户，我希望 Skill 任务不因无关的模型不可用而失败，且定时任务数量配额不会被绕过 | P0 |
| US-03 | 作为定时任务用户，我希望 CRON 只接受规范表达式，错过触发与工作日/日历不可用时的台账可对账，不出现静默丢槽或原因错记 | P1 |
| US-04 | 作为平台运维/管理员，我希望坏数据不热循环、多副本不重复准入、维护故障不长期阻断后续任务，且任务列表查询有界 | P1 |
| US-05 | 作为确认定时任务的用户，我希望确认卡片明确展示执行模式、执行内容、依赖与投递目标，避免合法但错的模式被直接确认；过期草稿有明确终态 | P1 |
| US-06 | 作为运维负责人，我希望同刻大量到期任务能被快速、公平地受理并排队，跳过原因与诊断信息可查，且不改变“Fire 时现准入”的语义 | P1 |
| US-07 | 作为排查线上问题的管理员，我希望关键失败（含凭据版本不符）携带非密钥定位信息，便于快速归因 | P2 |
| US-08 | 作为使用 Skill 的用户和运维，我希望 Skill stdout 超限能准确区分原因、保留并自动登记已产出的合法文件，模型补救交付后不再被追加矛盾的“技能执行失败”说明，导出包能准确展示原因与 Run 自身的模型调用统计 | P1 |

---

## 4. 功能需求

### 4.1 功能清单

| 功能ID | 功能名称 | 功能描述 | 优先级 | 来源用户故事 |
|--------|---------|---------|--------|-------------|
| FEAT-01 | 定时 AGENTIC 池成员凭据版本口径修正 | 快照冻结的成员版本必须与凭据版本同源 | P0 | US-01 |
| FEAT-02 | 定时 AGENTIC 摘要模型快照完整且生效 | 冻结可解析的摘要模型材料；不可用时不静默消失 | P0 | US-01 |
| FEAT-03 | SKILL 准入依赖按实际需要裁剪 | SKILL_PLAN 不再硬依赖模型 enabled/凭据 | P0 | US-02 |
| FEAT-04 | Schedule 数量配额在确认边界生效 | CREATE 确认时在用户配额锁内复检上限 | P1 | US-02 |
| FEAT-05 | CRON 严格 5 段校验与入口一致 | 契约、authoring、Draft、Fire 同口径 | P1 | US-03 |
| FEAT-06 | Misfire 计划槽计数与台账一致 | 每个计划槽恰好记账一次，边界不静默丢失 | P1 | US-03 |
| FEAT-07 | workday_only 与 misfire/日历不可用口径一致 | 所有 occurrence 类型统一日历判定并保留正确原因 | P1 | US-03 |
| FEAT-08 | Fire 准入校验投递渠道能力 | Fire 携带冻结路由通道并校验出站能力 | P1 | US-01 |
| FEAT-09 | 跳过路径前置预检 | 注定 QUOTA/OVERLAP 的 occurrence 不调用材料准入网络 | P2 | US-06 |
| FEAT-10 | 多副本去重准入与坏行隔离 | 同 occurrence 不重复 Admission；坏 Revision/非法 recurrence 不热循环并可见 | P1 | US-04 |
| FEAT-11 | 维护故障不长期阻断后续 Fire | leader/Redis 暂不可用时过期/残留执行不会永久阻断后续 occurrence | P1 | US-04 |
| FEAT-12 | 确认预览展示模式与执行内容 | 确认卡片/读面显式展示模式、执行内容、依赖、投递、预算 | P1 | US-05 |
| FEAT-13 | Draft 过期状态与清理 | 过期 Draft 返回/落库 EXPIRED，且保留清理不长期堆积 | P2 | US-05 |
| FEAT-14 | 同刻大批到期调度吞吐与公平性 | 有界并行准入、无重复、顺序与配额可预期；不改为提前生成 | P1 | US-06 |
| FEAT-15 | 任务列表最近 Fire 查询有界 | 每个 Schedule 只取最新 Fire，不随历史量线性膨胀 | P2 | US-04 |
| FEAT-16 | 定时任务诊断与可观测性 | 失败信息含非密钥定位字段；重复准入/坏行/准入时延可观测 | P2 | US-07 |
| FEAT-17 | Skill 输出边界失败与产物/终态口径修复（平台侧） | stdout 超限与输出目录超限分离；准确错误码/诊断；合法产物仍登记；补救交付后解除 pending failure；导出与后置模型调用统计修正 | P1 | US-08 |

#### FEAT-01: 定时 AGENTIC 池成员凭据版本口径修正

- **描述**: 定时快照中的池成员冻结版本必须取自凭据版本（与 API-09 校验同源），诊断信息带非密钥定位字段。
- **验收标准**:
  - [ ] 当成员的 `model_deployment.revision` 与 `model_credential.revision` 不相等时，定时 AGENTIC Fire 冻结的池成员版本仍与 API-09 期望一致；首个模型调用正常解析凭据、不再误报 `MODEL_CREDENTIAL_CHANGED`。
  - [ ] 真实轮换竞争（冻结后凭据版本前进或成员-凭据对变化）仍按设计释放未发送预占、有界重选/显式 `MODEL_CREDENTIAL_CHANGED`，不拿新 Key 消费旧槽位。
  - [ ] 回归测试覆盖“成员/凭据版本不同”的定时受理→Worker 解析链路；Run/WebChat 链路行为不变。
  - [ ] `MODEL_CREDENTIAL_CHANGED` 的错误日志/任务诊断含成员与凭据标识及期望/实际版本（非密钥），用户可见错误码保持稳定。

#### FEAT-02: 定时 AGENTIC 摘要模型快照完整且生效

- **描述**: 定时 AGENTIC 若配置摘要模型，其快照必须包含 Worker 恢复所需完整非密钥定义与池成员材料；解析失败不得被静默吞掉。
- **验收标准**:
  - [ ] 配置了摘要模型的 Agent，在定时 AGENTIC 执行触发上下文压缩摘要时，调用的是冻结的摘要模型目标（而非跳过摘要层或退回主模型）。
  - [ ] 摘要模型缺失/禁用/凭据不可用时，准入给出明确错误（按永久/临时分类落 Fire 与 `NEEDS_ATTENTION`/`ENDED(ADMISSION_FAILED)`），不以“静默无摘要”形式继续。
  - [ ] 快照体积上限、无密钥约束与不可变 hash 规则保持有效；Run 侧摘要模型契约不受影响。
  - [ ] 集成测试覆盖“配置摘要模型 → 定时 AGENTIC 受理 → 摘要层实际被调用”，以及不可用时的显式失败。

#### FEAT-03: SKILL 准入依赖按实际需要裁剪

- **描述**: 固定 Skill 定时（SKILL_PLAN）按设计只依赖 Agent/授权/Skill 与投递能力，不因模型禁用或凭据缺失被永久拒绝。
- **验收标准**:
  - [ ] 模型被禁用、无可用成员或凭据为空时，SKILL_PLAN 的 Draft 预检与 Fire 准入仍可通过，Fire 成功创建 Execution 并按冻结快照执行。
  - [ ] REMINDER 不依赖 Skill/Model/凭据/Tool；AGENTIC 仍完整要求模型、凭据、工具与记忆材料。
  - [ ] 快照契约对 SKILL/REMINDER 无需模型材料的形状给出一致定义，哈希/体积/无密钥校验保持；历史快照仍可读取执行。
  - [ ] 回归测试覆盖三种模式在“模型不可用”时的准入矩阵。

#### FEAT-04: Schedule 数量配额在确认边界生效

- **描述**: `PlatformSettings.schedule.max_schedules_per_user` 的占用必须在“确认创建 Schedule”的同一事务边界内、用户配额锁下复检，不再只在 Draft 创建时检查。
- **验收标准**:
  - [ ] 用户预创建多于上限的 Draft 后逐个确认，超出上限的确认返回 `SCHEDULE_QUOTA_EXCEEDED`，不产生超额 ACTIVE Schedule。
  - [ ] 并发确认同一用户多个 Draft 时，最终非终态 Schedule 数不超过上限，失败方无半条配置残留。
  - [ ] UPDATE Draft 不新增名额、不受单位上限阻塞；默认/自定义配额值仅由平台设置提供，不写死在代码/文案。

#### FEAT-05: CRON 严格 5 段校验与入口一致

- **描述**: 共享契约与所有入口只接受规范 5 段标准 CRON 表达式，拒绝其他字段数、别名与非法范围。
- **验收标准**:
  - [ ] 6 段表达式、`@hourly` 等别名、非法范围在契约校验、authoring 编译器、Draft 预检、Fire 构建规则任一路径均显式拒绝，错误码与字段位置稳定。
  - [ ] 合法 5 段表达式在本地时区/夏令时计算上的现有口径不变。
  - [ ] 直接调用 Draft API 与模型 authoring 工具两条入口的校验结果一致（同输入同结论）。

#### FEAT-06: Misfire 计划槽计数与台账一致

- **描述**: 错过区间聚合时，所有已到期计划槽的归属必须明确且恰好记账一次（执行 / 计入 missed_count 与 occurrence_count / DST gap 事件），不得静默丢失。
- **验收标准**:
  - [ ] 对任意指针与当前时刻，从原指针到新指针之间的本地计划槽数 = Fire 覆盖槽（含首个跳过槽）+ `missed_count` + DST gap 计数，且与 `occurrence_count` 增量一致。
  - [ ] 跨越 DST gap/fold、ONCE 错过、`until`/`max_occurrences` 终止的边界用例均满足上述等式。
  - [ ] 确认并实现后，`occurrence_count`、`max_occurrences`、配额统计与 Fire 历史一致。

#### FEAT-07: workday_only 与 misfire/日历不可用口径一致

- **描述**: `workday_only` 对所有 occurrence 类型统一判定工作日；非工作日与日历不可用的跳过原因正确、可见。
- **验收标准**:
  - [ ] 计划槽落在非工作日时，无论如期触发还是已进入 misfire 区间，都不会执行任务，并记录 `NON_WORKDAY`（或明确的聚合口径，不得误记为普通业务 misfire）。
  - [ ] 工作日历不可用时 fail-closed：不执行任务，跳过/失败原因可查（`CALENDAR_UNAVAILABLE`），不猜工作日。
  - [ ] 非 `workday_only` 的 Schedule 行为不变。

#### FEAT-08: Fire 准入校验投递渠道能力

- **描述**: 每次 Fire 准入须携带 Revision 冻结路由的通道信息并校验与投递意图的能力匹配。
- **验收标准**:
  - [ ] PUSH 且冻结路由通道不在平台出站通道词表内时，Fire 以永久准入错误 `SCHEDULE_DELIVERY_UNSUPPORTED` 处理（不建 Execution；CRON→`NEEDS_ATTENTION`，ONCE→`ENDED(ADMISSION_FAILED)`）。
  - [ ] NONE 或路由缺失时不误报；草稿预检与 Fire 准入使用同一口径。
  - [ ] 测试覆盖通道能力变化/非法通道时的 Fire 行为。

#### FEAT-09: 跳过路径前置预检

- **描述**: 对注定 `SKIPPED(QUOTA)` / `SKIPPED(OVERLAP)` 的 occurrence，在锁外网络准入之前完成可前置的判定；拒绝判定仍保持事务内权威复检与并发安全。
- **验收标准**:
  - [ ] 配额已耗尽或存在阻断根执行的 occurrence 不调用 Console 材料解析/快照组装，仍写 Fire 台账与事件并正确推进指针/计数。
  - [ ] 并发竞争下最终决定仍以 Fire 事务内复检为准；不存在跳过误判导致丢执行或重复执行。
  - [ ] 指标（跳过原因、准入失败、fire 创建）口径不变。

#### FEAT-10: 多副本去重准入与坏行隔离

- **描述**: 多副本 worker 下同一条 due Schedule 的同一 occurrence 不重复做材料准入；坏 Revision/非法 recurrence 不长期占住调度队头。
- **验收标准**:
  - [ ] 多个 worker 同时轮询时，同一 occurrence 的材料准入最多执行一次，其余副本不重复网络解析；仍保持“网络调用不持有 Schedule 行锁”与最终 CAS/唯一约束防重。
  - [ ] Revision 缺失或 recurrence 非法的 ACTIVE Schedule 不会每轮重复占据批次名额；记录明确错误/指标并推进到可恢复或 `NEEDS_ATTENTION` 状态，不静默空转。
  - [ ] 重复/坏行指标与日志可观测（不含密钥与敏感载荷）。

#### FEAT-11: 维护故障不长期阻断后续 Fire

- **描述**: 维护循环（期限 sweep/reclaim 等）在 leader 租约或 Redis 暂时不可用时，不得让已过期/失效的残留非终态执行无限期阻断后续 occurrence。
- **验收标准**:
  - [ ] 在 leader/Redis 暂不可用期间，已有过期非终态根执行不会让后续到期 occurrence 持续 `SKIPPED(OVERLAP)` 直到恢复；恢复后可正常续跑/收尾。
  - [ ] 不破坏租约 owner/epoch CAS 与“无权写结论的旧执行不得提交结果”的栅栏。
  - [ ] 测试注入 leader 不可用与过期残留场景验证行为。

#### FEAT-12: 确认预览展示模式与执行内容

- **描述**: Draft 确认前用户可见预览必须显式展示内部模式与执行内容（以及依赖、预算、投递目标），使语义性误识别可被发现。
- **验收标准**:
  - [ ] 预览（聊天文本与结构化预览）展示模式（提醒 / 固定 Skill / 智能体回合）、执行内容、依赖、投递目标、预算来源与首次触发时间；UPDATE 继续展示差异。
  - [ ] 用户确认仍绑定 draft_id/draft_hash 与确认来源 ref；模型同轮不能自确认。
  - [ ] 多语言固定文案从消息目录取值；敏感参数/凭据不出现在预览中。

#### FEAT-13: Draft 过期状态与清理

- **描述**: 超过有效期的 PENDING Draft 读取时呈现/记录 `EXPIRED`，确认返回过期错误；保留清理覆盖过期/取消 Draft 且不误删可重放记录。
- **验收标准**:
  - [ ] 过期 Draft 的读响应不再显示为可确认的 `PENDING`；确认返回 `SCHEDULE_DRAFT_EXPIRED`；同键同指纹幂等重放规则保持。
  - [ ] 过期/取消 Draft 按保留策略有界清理或落终态，长期运行不无限堆积；不影响已确认 Draft 与审计重放。
  - [ ] 幂等重放即使 Draft 已过期/取消仍返回首次响应。

#### FEAT-14: 同刻大批到期调度吞吐与公平性

- **描述**: 同一时刻大量 Schedule 到期（如 100 个/1000 个）时，在保持 Fire 时现准入语义下，以有界并行准入、去重、跳过预检和有界观测快速生成 Fire/Execution；不引入提前批量生成。
- **验收标准**:
  - [ ] 同刻到期的 K 个 Schedule 在同一调度 drain 内全部按计划时刻记 Fire（不因串行 admission 耗时被误判 misfire），并遵守配置的有界并发度。
  - [ ] 不重复准入；耗尽配额/被阻断的 occurrence 不消耗外部解析调用。
  - [ ] 进度可观测：due lag、准入耗时、积压/跳过原因可查；下游 claim 仍按现有策略 FIFO 与槽位限制执行。
  - [ ] 明确不做：提前生成未来 Execution/Fire、改变 claim 槽位模型、改变 AGENTIC 并发配额语义（见开放问题）。

#### FEAT-15: 任务列表最近 Fire 查询有界

- **描述**: 任务列表/详情的“最近一次 Fire”查询按每个 Schedule 取最新一条，不扫描全部历史。
- [ ] 查询扫描量与返回行数不随历史保留天数/触发次数增长（每个分页 Schedule 最多取一条最新 Fire 及必要关联）。
- [ ] 结果与现有 last fire 语义一致（含 skip/missed/DST/执行状态/时长/产物数）。
- [ ] 保留历史清理与索引约束满足 `RULE-data-001`。

#### FEAT-16: 定时任务诊断与可观测性

- **描述**: 关键失败与异常事件提供稳定结构化的非密钥诊断字段与指标，便于线上归因与容量评估。
- [ ] 准入失败、重复准入、坏 Revision/recurrence、Fire 跳过、配额/并发跳过均有结构化日志/指标，label 基数有界。
- [ ] `MODEL_CREDENTIAL_CHANGED` 等失败包含成员/凭据/版本等非密钥上下文；错误消息仍从消息目录/稳定错误码体系输出。
- [ ] 不泄露密钥、凭据明文、Prompt 正文或外部身份内部 ID。

#### FEAT-17: Skill 输出边界失败与产物/终态口径修复（平台侧）

- **描述**: 修复 Run `3c3258ae-…` 复盘发现的平台侧问题（Skill 脚本自身的 stdout 输出问题由生产侧单独修复）：区分输出流超限与输出目录限额/路径安全拒绝、正确上报原因与诊断、仅在产物完整性可证明时登记正常交付物、交付事实与失败调用产物关联匹配后才解除 pending failure、修正导出统计与失败证据投影。
- **验收标准**:
  - [ ] 沙箱 stdout/stderr 超限使用独立稳定的输出通知/错误码（`SKILL_STDOUT_LIMIT`，文案准确表述“技能标准输出或错误输出超过限制”，不拆分为两个码），输出目录文件数/大小超限继续使用 `SANDBOX_OUTPUT_LIMIT`，路径/符号链接违规保持 `SKILL_OUTPUT_PATH_INVALID`；三者不混用且目录安全拒绝始终优先；`SKILL_STDOUT_LIMIT` 在错误码目录、契约测试、消息目录中登记（422、非可重试）。
  - [ ] Skill 因 stdout/stderr 超限 `FAILED` 时，工具结果、`tool_call_audit`、导出包 `calls.csv`/`failures.csv`/`diagnosis`/`failure_evidence` 的 `error_code`、`error_message`、`diagnostic`（含 `output_notice`/`output_truncated`）能明确显示超限原因，不再折叠成普通 `SKILL_EXECUTION_FAILED`；与 `result_profiles` 因 `output_truncated` 产生的 `result_error_code` 冲突时明确优先级，真实 stdout/stderr 超限原因仍可诊断；`exit_code=0` 不再造成“成功失败原因不可见”。
  - [ ] 产物登记资格统一由共享 Skill 层判定（Runtime 与 Worker 复用），结果契约明确三态（已验证通过 / 已验证失败 / 因截断无法验证）；区分“可登记为正常交付产物”与“可作为失败补救证据”：① 正常退出且输出完整可登记且可作补救；② stdout/stderr 超限但进程自然完成（`exit_code=0`、未被宿主强制终止）、契约已验证通过（或无显式契约）、无目录/路径错误且完整性可验证时可登记且可作补救；③ stdout/stderr 超限后进程被强制终止或文件完整性无法证明时不得登记为正常交付物、不得作为补救证据；④ 输出目录限额/路径/符号链接违规一律不登记部分产物且不得作补救（即使 `status=SUCCEEDED` 或同时出现 `SKILL_STDOUT_LIMIT`，目录安全判定优先）；⑤ 显式结果契约验证失败按既有契约语义处理且不得补救；因输出截断无法完成契约验证时主错误仍可准确归因为 `SKILL_STDOUT_LIMIT`，但不得仅凭未发现其他契约错误就认定通过，必须保守视为不可登记/不可补救。不得通过解析业务文件猜测完整性；强制终止留下的不完整文件不得通过 workspace 路径重新登记绕过共享资格判定。
  - [ ] 失败提示（`failure_hint` / `render_pending_failure`）对 `SKILL_STDOUT_LIMIT` 与 `SANDBOX_OUTPUT_LIMIT` 给出具体可操作说明（提示大结果写文件而非 stdout / 缩小输出），不再显示“技能执行失败/联系管理员”的泛化文案；固定文案走消息目录（zh-CN/en-US）。
  - [ ] 同一 Run 内解除输出边界失败 `failure_pending` 必须满足：完整补救 = 产物完整性可证明 AND 必需产物集合非空 AND **全部必需产物登记成功** AND 全部对应不可变版本确认交付；当前 pending 是输出边界 CONTENT failure（`SKILL_STDOUT_LIMIT`/`SANDBOX_OUTPUT_LIMIT`）；`deliver_artifact` 交付结果已确认（不是 `UNCONFIRMED`/失败）；交付产物与本次失败调用产生且完整性可证明的产物属于同一不可变版本（`artifact_id` + 不可变版本/校验和来源匹配，不可是同一 Run 其他产物、历史产物或同路径被覆盖后的其他版本）；同一产物重复交付不增加已完成数量；任一必需产物登记失败时保留必需产物数与登记失败可定位诊断，不得缩小集合后错误解除；失败调用的全部必需产物均被确认交付，不能因其中一个成功掩盖其余缺失或登记失败；输出边界失败关联判定优先，不能被另一次同工具无关成功调用绕过；产物引用与已确认交付集合必须随现有 FailureState 序列化、Checkpoint 与事件重放恢复（部分交付恢复后保留集合、新失败替换旧失败不继承旧集合、缺少关联证据保守保留 pending）；未验证写、安全 gate、blocked attempts 保持原有约束。解除后保留 `last_failure` 与全部技术证据，成功终态不再追加矛盾/重复失败说明；普通 Skill 执行失败后交付文件不清除 pending；其他失败类型的规则不变。
  - [ ] 导出包修正：先做一次模型调用投影分类并让所有汇总共用结果：Run 的 `model_call_count`、`total_model_latency_ms`、模型重试 `retry_count`、`slowest_steps` 中的模型调用及任何模型 Token 汇总只统计 `scope=RUN`；后置记忆整理等调用标为 `POST_RUN` 并在 `model_calls` 完整明细保留；`BACKGROUND` 只是模型池资源调度类别（Run 内摘要压缩与记忆整理都使用），不得单独归为 `POST_RUN`，分类顺序为：明确的记忆整理归属 → `POST_RUN`；明确主模型/Run 内摘要归属 → `RUN`；缺少业务归属时以 `create_time > end_time` 辅助（Run 已结束且时间完整）；缺时间或 Run 未结束 → 默认 `RUN`（`DEFAULT_RUN_UNKNOWN`）不凭空认定后置；Task 导出保持自身执行口径；导出中说明分类依据与限制；不新增逐行数据库查询、数据库字段或复杂关联。
  - [ ] Run 成功但存在已确认工具失败（含已补救的失败）时 `failure_evidence` 由 Console 既有诊断/工具审计投影补齐（不直接依赖 Runtime 应用层，涉及共享纯数据投影时下沉共享包），按 `tool_call_id` 等稳定身份去重，保留真实失败时间/错误码/诊断/截断标记，与 `diagnosis`/`failures.csv` 一致；成功 Run 可存在历史失败条目但不虚构 `decisive_failure`（为 null），Run outcome 仍为实际成功状态。
  - [ ] 回归测试覆盖成功遗留失败脚注、stdout 超限（含 `exit_code=0`、进程被强制终止、outputs 存在）、组合故障（stdout 超限+输出目录超限/路径非法、exit_code=0+目录超限、stdout 超限+显式结果契约失败）、交付关联矩阵（完整产物/同 Run 其他产物/历史产物/同路径覆盖版本/未确认交付/普通执行失败/同时存在未验证写）、导出分类边界与汇总一致性、诊断/消息无密钥、Worker/Runtime 输出登记一致性；既有 stdout 超限验收探针同步调整；场景 S-12/E-07 人工验收。

---

### 4.2 边缘情况

| 场景 | 预期行为 |
|------|----------|
| 成员关系版本与凭据版本号不同（任一先自增） | 定时 AGENTIC 不因字段错配失败；真实轮换仍安全释放并显式失败/重选 |
| 摘要模型被禁用/删除/无凭据 | 准入明确失败并可见，不静默跳过摘要层 |
| 同一用户批量创建/并发确认多个 Draft | 不超过 `max_schedules_per_user`，失败方无残留 |
| 6 段 CRON / `@hourly` 从任意入口提交 | 显式拒绝，统一错误码；合法 5 段行为不变 |
| 调度器停顿跨越多个计划槽 | 所有已到期槽恰好记账：单条 skip Fire + missed_count + 计数一致；不补发 |
| 周末任务进入 misfire 区间 | 不执行，原因按 `workday_only` 规则可查 |
| PUSH 路由通道后续失效/不合法 | Fire 准入失败，不建 Execution，不把错误推迟到投递后才暴露 |
| 同刻大量到期 + 同用户 AGENTIC 并发限额 | 超限 occurrence 按现有口径写 `SKIPPED(QUOTA)` 并可查；是否排队见开放问题 |
| worker 多副本同时轮询 | 同 occurrence 单次准入、单 Fire、单 Execution |
| Schedule 的 Revision 缺失/损坏 | 不热循环，不饿死其他 Schedule，明确告警/待处理 |
| Redis leader 不可用 + 存在过期执行 | 后续 Fire 不被永久阻断，恢复后执行正确收尾 |
| 过期 Draft 被读/确认/重放 | 读面不呈现可确认 PENDING；确认返回过期；同键重放返回首次结果 |
| 任务有 90 天高频历史 | 列表页查询耗时/扫描量与历史量无关 |

---

## 5. 非功能需求

| 指标ID | 类型 | 要求 |
|--------|------|------|
| NFR-REL-01 | 可靠性 | 每个 occurrence 最多一个 Fire、最多一个 Execution；多副本、重试、回收、取消、等待续接保持原子状态/事件边界与 owner/epoch CAS；不得出现重复执行或静默丢台账 |
| NFR-REL-02 | 可靠性 | 保持“每次 Fire 现解析当前依赖并冻结不可变快照”语义；配置/授权变化只影响后续新 Fire；不做提前生成 |
| NFR-REL-03 | 可靠性 | 维护循环/leader 故障降级期间，不破坏租约栅栏，且不永久阻断后续 Fire |
| NFR-REL-04 | 可靠性 | Skill 输出边界失败不丢失已完整产生的合法产物（stdout 超限但目录完整时登记）；补救交付成功后不残留误导性的 pending failure 终态说明；导出失败证据与 Run 模型调用统计口径一致 |
| NFR-PERF-01 | 性能 | 跳过路径不发起材料解析网络调用；任务列表查询扫描量与历史行数无关；同刻大批到期按有界并发处理且无重复准入 |
| NFR-PERF-02 | 性能 | 定时任务读取/预览/草案服务不引入固定 CPU 热点或 N+1 查询 |
| NFR-SEC-01 | 安全 | 快照、预览、错误消息、日志、指标 label 不包含密钥/凭据明文/敏感载荷；跨租户/跨用户访问保持 404/鉴权边界 |
| NFR-COMPAT-01 | 兼容性 | 已存在的 Schedule/Revision/Snapshot v4 历史行可继续读取与执行；不需要用户重建存量 Schedule；错误码与对外响应保持稳定 |
| NFR-OBS-01 | 可观测性 | 新增指标 label 基数有界；失败与跳过原因可聚合；告警/日志可关联 tenant/schedule/execution/fire 非密钥标识 |
| NFR-TEST-01 | 测试 | 关键流程用真实 PostgreSQL/Redis/HTTP 边界或多服务集成测试覆盖；纯函数（recurrence/配额/校验）覆盖边界用例 |

---

## 6. 范围与边界

| 类别 | 内容 |
|------|------|
| **范围（In Scope）** | FEAT-01 ~ FEAT-17：定时任务链路的契约、Console 准入材料、Worker 调度/准入/执行/投递/读取、Runtime authoring/确认预览、配额与保留、诊断与测试；FEAT-17 平台侧 Skill 输出边界/产物登记/失败收尾/导出统计修复；必要的 Spec Delta |
| **非范围（Out of Scope）** | 1）提前批量生成 Fire/Execution（明确不采用）；2）新增调度模式或改变 REMINDER/SKILL/AGENTIC 派生规则；3）改变 Worker 槽位数量/部署副本数（容量调优属运维，不属于本需求代码）；4）改为多租户公平调度算法（除非 FEAT-14 验收要求最小公平性）；5）平台配额具体取值调整；6）**具体 Skill 脚本（如 incident-db-query）自身的 stdout/文件输出行为由生产侧单独修复，不在本需求代码范围** |
| **前置假设** | 沿用 scheduled-task-v2 的 Fire/Revision/Snapshot/Delivery 核心模型；产品确认开放问题中的口径后进入设计 |

---

## 7. 依赖与风险

### 7.1 项目依赖

| 依赖方 | 依赖内容 | 最晚交付时间 | 风险等级 |
|--------|----------|--------------|---------|
| Console 准入材料服务 | FEAT-01/02/03/08 的材料形状与模型依赖裁剪 | 与设计同步 | 高 |
| Worker 调度与执行 | FEAT-01/02/06/07/09/10/11/14 | 与设计同步 | 高 |
| Runtime authoring/预览 | FEAT-05/12 | 与设计同步 | 中 |
| Specs | `harness-time/worker/snapshot/model/data` 的 Delta（若口径变化） | archive 前 | 中 |

### 7.2 风险识别

| 风险ID | 描述 | 影响 | 缓解方案 |
|--------|------|------|---------|
| R-01 | 快照 v4 中 `model` 为必填结构，SKILL/REMINDER 去模型耦合需要契约设计取舍 | 契约变更与兼容 | 设计阶段明确“无模型模式”的显式快照形状，不造兼容 shim，按项目规范同步改写 spec |
| R-02 | Misfire 边界槽与 `WAITING_*` 阻断语义当前有测试固化，改口径可能影响存量行为 | 行为变化 | 在开放问题确认后按新口径更新测试与文档 |
| R-03 | 多副本去重准入若引入新状态机，可能与暂停/更新/取消竞态 | 重复/丢 Fire | 设计沿用现有锁序与 CAS，补并发集成测试 |
| R-04 | 大批到期并行准入可能放大 Console/DB 瞬时压力 | 调度抖动 | 有界并发、跳过预检、指标区分 due lag 与准入耗时 |

---

## 8. Existing Spec Constraints

| Spec/Rule | 约束 | 对范围/验收的影响 | 状态 |
|-----------|------|------------------|------|
| `time/harness-time#RULE-time-001` | 调度按 IANA 本地计划槽；不得伪造 UTC Fire；计划槽计数、聚合错过与结束条件一致 | FEAT-05/06/07、NFR-REL-01 | applied |
| `time/harness-time#RULE-001` | Draft 创建时默认时区来源与显式存储 | FEAT-05/12 预览时区展示 | applied |
| `worker/harness-worker#RULE-worker-001` | PG 为 Schedule/Fire/Execution/lease 唯一权威；锁外准入、锁内复检；原子写唯一 Fire 与 Execution；claim/lease CAS；全局锁序；deadline 必须执行 | FEAT-01/09/10/11/14、NFR-REL-01 | applied |
| `snapshot/harness-snapshot#RULE-snapshot-001` | 执行前冻结完整非密钥材料（含模型池与摘要模型）；配置变化只影响后续新执行；不可截断/替代 | FEAT-01/02/03、NFR-REL-02 | applied |
| `model/harness-model#RULE-model-001` | 模型调用只走 OPENAI 兼容协议，Agent 显式 model_id，无平台默认模型回退 | FEAT-01/02/03 | applied |
| `secret/harness-secret#RULE-secret-001` | 密钥不得进入日志、审计、Snapshot、Prompt、API 响应 | FEAT-01/02/08/12/16、NFR-SEC-01 | applied |
| `persistence/harness-data#RULE-data-001` | 表/时间/JSON/唯一约束/索引等统一数据口径 | FEAT-04/13/15、NFR-REL-01 | applied |
| `api/harness-api#RULE-api-002` | 创建/确认类 POST 的幂等重放与指纹 | FEAT-04/13 确认/重放验收 | applied |
| `test/harness-test#RULE-test-001` | 关键流程真实边界集成测试；浏览器场景人工 | NFR-TEST-01 与各 FEAT 验收 | applied |
| `artifact/harness-skill#RULE-006` | Skill 执行独立记录真实退出事实、执行判定与业务结论；受信 profile 才能将非零退出判为业务结果 | FEAT-17 的 stdout 超限/输出目录限额分类与错误诊断 | applied |
| `artifact/harness-skill#RULE-012` | Skill 过程状态/缓存/原始响应/临时文件不得写入 `SKILL_OUTPUT_DIR`，输出目录只放交付物 | FEAT-17 产物登记边界；具体 Skill 修复在生产侧 | applied |
| `artifact/harness-skill#RULE-018` | 共享工作区输出按可信执行归属/当前尝试/有效租约定位并发布不可变版本 | FEAT-17 Runtime/Worker 产物登记一致性与交付事实 | applied |
| `artifact/harness-skill#RULE-019`（本需求 Spec Delta 新增） | 输出流超限/目录限额/路径安全分别识别且目录优先；仅可信完成事实证明完整且契约已通过才可登记/补救（截断无法验证保守不可补救）；完整补救须全部必需产物登记成功且确认交付不可变版本匹配；状态随序列化/恢复保留；导出区分 Run 执行期与后置调用（`BACKGROUND` 不能单独判定） | FEAT-17 产物完整性、交付关联、恢复一致性、导出统计与验收 | planned |

---

## 开放问题（已由设计评审定案，详见后端设计 §5.3）

| 编号 | 问题 | 定案结论 |
|------|------|-----------|
| OQ-01 | Misfire 窗口内、落在 `[now - grace, now]` 的已到期计划槽应如何处置？ | 执行最近一次合法槽，其余已到期槽聚合 MISFIRE 记账；DST gap 只计槽与独立事件，不计入 missed_count |
| OQ-02 | `WAITING_EXTERNAL/WAITING_HUMAN` 是否继续占 Schedule 并发槽并阻断 `SKIP_IF_RUNNING`？ | 保持阻断与占槽，避免同一任务重叠执行 |
| OQ-03 | 同刻大批 AGENTIC 到期且用户并发额度已满时，应“立即 `SKIPPED(QUOTA)`”还是“排队等待并发额度”？ | 保持立即 `SKIPPED(QUOTA)`，不引入新排队机制 |
| OQ-04 | SKILL/REMINDER 无模型需求时，快照中 `model` 的结构口径（保留身份占位还是显式可空）？ | 保留 `SnapshotModel` 必填与必要身份，移除无消费方的模型池/凭据/摘要查询 |
| OQ-05 | FEAT-14 是否需要最小租户公平性（避免单租户大量到期/立即任务饿死其他租户）？ | 本次不扩展新的公平调度算法 |
| OQ-06 | Draft 保留清理策略是“过期即清理”还是“过期后保留一段时间再清理”？需给出保留设置归属 | 使用现有平台设置体系统一管理，新增 `max_draft_history_days` |

---

## 附录：术语表

| 术语 | 定义 |
|------|------|
| PRD | Product Requirements Document，产品需求文档 |
| US | User Story，用户故事 |
| FEAT | Feature，功能项（US 的实现载体） |
| NFR | Non-Functional Requirement，非功能性需求 |
| Fire | 一次计划 occurrence 的台账记录 |
| Execution | 一次 Task 执行行，绑定 Fire/Revision 与不可变 Snapshot |
| Admission | Fire 时解析当前依赖并冻结 Snapshot 的准入过程 |
| MISFIRE | 超过宽限期未处理的错过区间聚合跳过 |
| Draft | 用户确认前唯一的 Schedule 配置载体 |

---

*文档结束*
