---
design_template: full
requirement: schedule-snapshot-schema-and-tool-prompts
status: draft
---

# 定时任务快照校验与平台工具提示词设计

## 1. 评审范围

2026-12-25 · v0.2 · 待评审 · [PRD](schedule-snapshot-schema-and-tool-prompts.prd.md) · [人工场景](schedule-snapshot-schema-and-tool-prompts.scenarios.md)

**改动限定在三个职责内。** Contracts 在一个入口区分参数声明和赋值，Worker 复用同一组准入读取字段并安全记录拒绝原因，Runtime 与 Worker 在已有装配点精简文案。校验与文案可分别发布、回退。复用调度状态机、权限、租约、事务和现有测试。

## 2. 代码证据与验收目标

以 `3cc7ea45` 及当时未提交改动为准。生产时间线来自 PRD §9，未访问生产。

- **故障根因**　`ScheduleResolveService._mode_skills` 在 `tools_allow=[]` 时取当前有效 Skill。`_snapshot_skills` 会冻结完整 frontmatter，连未被选用的 Skill 也会进入 `TaskExecutionSnapshotV4._no_secrets`。`_reject_secret_keys` 把所有字典键都当配置键，合法 `properties.api_key` 因此在模型调用前就被拒绝。缩短业务 prompt 无法消除误判。
- **本地复现**　用 `tests/agent_worker/test_scheduled_v2_snapshot.py` 的合成材料和 `FakeMaterialsClient`，固定同一 AGENT_TURN 修订、空工具清单、短文本 `check`。原始 Draft 预检、Fire 和 Resume 准入均通过。仅添加通过 `SkillInvocationContract` 校验的字符串属性 `api_key` 后三者均拒绝，与实际在 `model.params` 赋值同码。单测快照的四个入口 × 八个禁键名 **32/32 误拒**。现有契约及提示词测试 96 项通过，未覆盖该边界。
- **日志风险**　`snapshot.py` 把 `str(exc)` 传给 Worker。非法版本、预算类型和动态父键三组异常都带出合成输入标记，准入 warning 还包含 `input_value`。

| 需求 | 必须保持的行为 | 验证 |
|---|---|---|
| US-01、US-02 · FEAT-01 | 声明原样冻结，实际禁键仍拒绝 | §3.1，TC-01、TC-02，S-01、E-01 |
| US-01 · FEAT-02 | 跟随授权准入，原修订恢复，快照读回一致 | §3.2、§3.4，TC-03、TC-04，S-01、S-02 |
| US-02、US-03 · FEAT-03 | 拒绝可定位，外部错误码及修复动作保留 | §3.1，TC-05，E-01 |
| US-04、US-05 · FEAT-04 | 两端固定文案减少，任务行为和业务文本保持 | §3.3，TC-06、TC-07，S-01、B-02 |

## 3. 设计

### 3.1 复用 v4 校验和异常出口

Draft 与 Confirm 经过 `ScheduleDraftPreflight.run`，Fire 与 Resume 经过 `admission_request_from_revision → ScheduleAdmissionService.admit`，最终都调用 `build_snapshot → build_schedule_snapshot`。读回 `load_schedule_snapshot` 也校验 v4。只在 `packages/contracts/src/muad_contracts/scheduling.py` 的现有递归扫描中区分位置。保留 `scan_draft_secrets`、导入校验和实际调用参数校验。

**INV-01 · 只有声明名可豁免。** 从快照根按字段与数组下标识别四个入口。不得用字符串后缀匹配或全局跳过 `properties`。

| 入口或边 | 处理 |
|---|---|
| `skills[i].frontmatter.invocation_contract.schema` | 复用 `skill_invocation.py` 的对象结构约束，顶层属性定义须为对象。结构不符时按普通数据扫描，不重复解析整份快照。 |
| `tools[i].input_schema`、`mcp[i].definitions[j].input_schema`、`mcp[i].definitions[j].inputSchema` | 只识别该层的对象 schema。两种 MCP 字段均为 `frozen_mcp_tool_schema` 现有输入，同时出现时分别检查。 |
| schema 内的 `properties` | 只豁免映射中直接成员的名字，定义须为对象或该位置允许的布尔 schema。定义本身继续递归。子 schema 只沿合法结构进入，见下文。 |
| 其他位置及错误形状 | 逐键按 `strip().lower()` 查原 `FORBIDDEN_SNAPSHOT_KEYS`。数据子树不能重新匹配入口。命中即拒绝，不删字段、不截断。 |

子 schema 的单值位置包括 `items`、`additionalItems`、`contains`、`additionalProperties`、`propertyNames`、`not`、`if/then/else`、`unevaluatedItems/unevaluatedProperties`、`contentSchema`。列表位置包括 `allOf/anyOf/oneOf`、`prefixItems` 和数组形式的 `items`。`$defs/definitions/patternProperties/dependentSchemas/dependencies` 仅对子 schema 值下钻，集合键仍检查。不跟随 `$ref`，不引入通用 Schema 解析器。

- ✅ `properties.api_key = {"type":"string","description":"参数说明"}`、`items.anyOf[0].properties.token` 原样保留。合法枚举、默认值和示例不因非空一律拒绝。
- ❌ `input_schema.properties.api_key = "x"`、`properties.x.default.properties.secret`、`agent.runtime_config.properties.api_key`、`mcp[i].headers.Authorization` 和 `input.api_key` 均拒绝。`default/examples/enum/const` 内的对象按普通数据扫描。

**INV-02 · 不改变冻结事实。** v4 版本、完整依赖和授权、字节封存、哈希与超限拒绝沿用 `snapshot.py`。读回按原始 JSON 验哈希，失败阻止执行，不重取实时依赖。单次扫描维护局部路径栈，只在拒绝时格式化，时间随节点和键总长度线性增长，普通路径空间随嵌套深度增长。仅在命中候选禁键后，本次校验临时标记该 schema 的合法属性映射。

**INV-03 · 失败可定位且无输入正文。** 在 `snapshot.py` 让构建和加载共用一次安全错误转换。`ScheduleSnapshotInvalid` 只携带固定分类和安全路径。模型级错误的 `loc` 实测为空，禁键路径需由扫描处提供。保留固定字段、数组下标和规范禁键名，动态键写 `*`，如 `/tools[0]/input_schema/properties/*/default/token`。位置不明时保留最近可信路径。禁止透传 `str(exc)`、原值、动态键、校验消息或异常链。

Worker 在 `application/schedule_admission.py`、`schedule_drafts.py` 和 `agentic/snapshot.py` 复用 `structured_log_fields`。用 `source/error_type/reason` 区分快照构建或加载、修订解析或模板渲染、物料拒绝。仅处理预期异常，复用 `classify_failure` 和现有优先级。禁键仍为永久 `SCHEMA_INCOMPATIBLE`，修复动作 `UPDATE_SCHEDULE_DEPENDENCY`。超限仍为 `SNAPSHOT_TOO_LARGE`。保留 `schedule_admission_failed` 的错误码与 `permanent`，阶段只记日志，`schedule_admission_failed_total` 不加维度。

### 3.2 Fire 与 Resume 共用修订列，降低数据库 I/O

`schedule_confirm.revision_values` 同时保存 `payload_json`、`normalized_goal` 和 `preflight_json`。AGENT_TURN 的目标就是 prompt，`build_preview` 的 `payload` 与 `what` 又各含一份。当前 `scheduler/service.py::_scan_statement` 和 `application/schedule_admission.py::load_revision_delivery` 都读整行，取回了准入不用的副本。

沿用 Worker `worker/egress_source_lease.py` 的 `load_only` 做法。在 `RevisionDelivery` 所在模块维护一组只读列，两个查询共用，开启 `raiseload=True` 防止隐式补查。保留现有外连接、租户、软删、路由状态、游标和排序条件。详情、历史、确认写入不变。

| 消费方 | 所需的 `TaskScheduleRevision` 列 |
|---|---|
| `_plan`、`_policy`、`_resume_end_reason` | `recurrence_kind, cron_expr, run_at, timezone, schedule_policy` |
| `admission_request_from_revision`、投递检查、配额和写入 | `id, mode, payload_kind, payload_json, delivery_intent` |
| `_fire_input` | 另需 `context_json, session_target` |

**隔离查询实验**　使用工作树 ORM 生成表和索引，取两条现有 SQL 与只改变返回列的对照 SQL。在一次性、断网 PostgreSQL 15.18 中装入 32 条到期 AGENTIC 计划，短指令、无推送。用每行 ID 和序号生成定长十六进制 prompt，按上文四处存放。每条先预热，再交替执行 3 组，每组 20 次。下表为原查询 → 精简查询。字节用二进制 `COPY` 结果大小，逻辑读用 `pg_stat_statements` 单次共享缓冲块命中，耗时用三组平均执行时间的中位数。

| 查询与字符数 | 返回行 | 结果字节 | 共享块命中 | 数据库执行耗时 ms |
|---|---:|---:|---:|---:|
| 扫描，40 | 32 | 22,133 → 10,933 | 4 → 4 | 0.0873 → 0.0579 |
| 扫描，6,732 | 32 | 878,709 → 225,077 | 400 → 133 | 1.0162 → 0.3253 |
| 恢复，40 | 1 | 598 → 248 | 3 → 3 | 0.0061 → 0.0046 |
| 恢复，6,732 | 1 | 27,366 → 6,940 | 16 → 8 | 0.0357 → 0.0125 |

已逐项比对四个消费模块的修订字段和 ORM 生成的 SQL。两个查询各返回上述 12 个修订字段，`FROM` 后的连接、过滤、排序、分页均未变，各执行一次 SELECT。所有样本的 `shared_blks_read` 都是零，只证明热缓存下的结果量和长文本逻辑读下降。冷缓存、并发及端到端性能按 TC-04 验收。无需跨请求缓存或复用旧预检结果。

### 3.3 平台提示词只在已有装配点去重

**INV-04 · 保留工具和行为。** 工具名、顺序、schema（含字段说明）、处理函数、权限、并发和重试语义均保持。每个宿主固定文本必须下降，任一语义或性能回退即撤回相应文案。

| 实测基线，UTF-8 字节 | 工具数 | 顶层描述 | 参数说明 | 系统段 | 无人值守段 | 总计 |
|---|---:|---:|---:|---:|---:|---:|
| 交互 AGENT | 35 | 16,078 | 7,145 | 1,106 | 0 | 24,329 |
| 定时 AGENTIC | 11 | 2,997 | 145 | 1,053 | 1,052 | 5,247 |

| 装配点 | 观察和设计 |
|---|---|
| Runtime `application/task_tools.py::_schedule_specs` | 三个同时注册的提案工具重复 151 字节前缀。预览与另轮用户确认集中写在 `draft_schedule`，更新和提升只写差异。渠道规则沿用共享 `delivery` 参数说明。保留意图选择、缺值澄清、时区、更新继承、成功调用复用和安全展示。 |
| `packages/agent-tools/src/muad_agent_tools/shared/execute.py::_execute_description` | 错误与凭据尾段已共用。工作区统一说明直接执行、按平台审批策略处理，交互 ASYNC 参数仍只确认一次。`multi_tool` 也用于非定时任务，只有定时输入声明无人审批。保持执行目标、正式技能与草稿隔离、授权会话、纠错与交付规则。 |
| Worker `agentic/turn_result.py` 和 Agent Core `prompt/unattended.py` | 无变化时抑制正文、保留附件的效果出现三次。保留状态字段说明，顶层只讲用途，无人值守段保留何时记录结果、阻塞原因、空结果、时间范围和禁止挪用旧数据或声称送达。 |
| `skill_tools.py`、`prompt/builder.py` | 调查发现目录和搜索都讲发现路径。保留宿主差异与现有语言、时区、目录截断和分页，本轮不为缩短字节修改这些段。 |

<details>
<summary>基线复测方法与结构指纹</summary>

用 `make_materials(mode=AGENTIC)` 的单个 `report` 测试技能，开启工作区平台会话，无外部 MCP。Runtime 按 `executor.build_registry` 装配带路由、执行身份、submission、默认记忆、任务/投递/导出客户端、workspace 和 draft 的 WebChat，补 `HumanQuestion.definition()`，无绑定动作和特殊导出授权。Worker 按 `test_schedule_tool_policy._frozen` 的定时上下文装配 `agentic.tools.build_registry`，跟随授权，仅一个 `execute_skill` 条目，提供查询、附件、输出、Skill 和 workspace，`human=None`。

汇总 `model_tools()` 每个顶层描述和 `input_schema` 内所有字符串 `description`，重复发送按次数计。`DefaultPromptBuilder.build` 用 `zh-CN`、`Asia/Shanghai`、`instructions="I"`、单条 `PromptSkill("demo","Demo","Sample")`，交互固定回复语言。减去指令与目录行本身，保留分隔符。`UNATTENDED_CONTRACT` 在定时用户输入中另计一次。排除动态业务内容和 JSON 结构。关闭平台会话后分别为 23,895 和 4,813 字节，交互无路由为 23,993，定时只允许一个 Skill 为 4,650。

`canonical_json([[t.name, t.model_name, t.input_schema] for t in tools])` 的 UTF-8 SHA-256 在交互端为 `39735371f1d9350f14537836b16e341531cbdd399b2a20f5f26de2c37b8df455`，定时端为 `767c5f30d6cf90973035d0fe1e3eedcd36f887281980ac65cb876439e3c39499`。

</details>

### 3.4 不变量与失败处理

计划内容归 Revision，当前有效依赖归 Console，已创建的执行只读自身冻结材料。沿用 `TaskSchedule → TaskScheduleRevision → ScheduleFire → TaskExecution`，一次触发至多一个根执行。以下均复用现有机制。

| 步骤 | 失败、中断与重入 | 验证 |
|---|---|---|
| INV-05 · Draft / Confirm | 预检无执行、无投递，失败无新草稿。预览未可靠发布不能确认。确认重查依赖，锁内复核身份、版本、有效期和用户动作，拒绝或冲突不改计划。提交失败回滚，重放查原回执。 | TC-03、B-02 |
| INV-06 · Fire | 锁外准入，锁内复核租户、修订、槽、租约与配额。过期结果作废。永久拒绝记录 `FAILED_ADMISSION`，无执行，CRON 需关注、ONCE 结束。临时失败沿原重试策略。`write_fire` 同事务提交或回滚释放锁，重领按槽去重。 | TC-04、S-01、E-01 |
| INV-07 · Resume | 锁外重检，锁内复核状态、配置版本和修订。冲突不覆盖。成功且有未来槽才按原修订启用，保留旧失败，不补跑。拒绝时周期计划状态不变，单次结束。 | TC-04、S-02 |
| 执行与交付 | 非法快照或哈希不符阻止执行。调用结果未知不盲重做，保留调用和投递回执，按原路径释放租约及工作区。 | TC-02、TC-06、TC-07 |

### 3.5 代码复审补充

- TASK-001 · 仅当普通递归遇到禁键名才校验所属入口。每个命中声明的 Skill 契约在本次扫描内最多校验一次。类型、组合、列表和映射的所有成员结构都必须有效，任一错误即拒绝豁免。复测多 Skill 的 argv、stdin 与嵌套结构，独立对照扫描、读回和构建。
- TASK-002 · 工具清单从同一结构化契约解析。物料失败只输出可信分类、修复动作与可验证的提示。畸形成功封套按临时物料错误处理，非法预算或修订按确定性错误处理。冻结内容损坏在执行器入口保留错误码并禁止重试。起草和恢复按未来槽渲染校验容量，确认重验，Fire 仍重新准入。真实投递按任务核对渠道收件与工具审计。
- TASK-003 · 单次执行内复用已验哈希的冻结对象与已读取的定时上下文，恢复和 SkillRunner 不再重复解析。上下文只查需要的计划字段及修订时区。保留租户、软删、关联和缺失校验。TC-04 同时记录累计吞吐与分轮均值，分别复测空技能和多技能的数据。
- TASK-004 · 补充真实模型的提问、用户回答、恢复、执行与拒绝样本，区分自然首轮和预置已提问的恢复分支。强制确认授权需独立业务决策，本次不变更提交权限。

## 4. 发布与回退

- 先验证校验修复及 SQL，再独立验证文案。观察已有准入失败原因、预检、到期延迟、快照大小和需关注数量。查实际 Fire 时按租户与计划槽核对，不以日志替代提交事实。
- 无迁移、回填、双写、降版或兼容适配。旧 Worker 会拒读新放行的声明。上线前停止旧实例调度和领取，核实退出后再切换。回退校验前检查待执行、运行、等待和重试任务，有新放行快照时由修复版读完或向前修复。查询列和文案可独立回退。
- 不修改业务 prompt、Agent instructions、Skill 包、工具权限和 schema、提示长度上限、压缩、投递、UI 或历史数据。保留临时修订 11，不自动恢复计划或重放。上线后由运维核对原有每日计划自然触发的结果。

## 5. 评审重点

| 风险 | 决策与责任人 |
|---|---|
| RISK-01/02 · 声明被误当赋值或成为绕过入口 | Contracts 负责结构边界。平台凭据由 Owner 隔离，禁键扫描无法识别任意字符串中的凭据。TC-02、TC-05 验证，泄漏阻断发布。 |
| 少读列导致缺字段或隐式 SQL | Worker 负责复核关闭会话后的消费路径，TC-04 必须实测达标。运维负责确认旧 Worker 能先退出。无法退出时阻断校验修复上线。 |
| RISK-03/04 · 文案改变路由或业务约束 | Runtime 与 QA 在 P1 验收前锁定模型版本和采样设置。未完成真实模型配对评测不判通过，不阻塞 P0。 |

现有规则允许精简读取列，同时要求持久化完整非密依赖。`snapshot/harness-snapshot` 约束的是实际平台凭据，字段名可以出现在契约中。本次没有阻塞最优方案的规则。若实现验证发现冲突，在对应任务用 Spec Delta 修正规范，不引入兼容层。

## 6. 验收与回归

以下是验收条件，尚未实现。复用 `tests/` 下现有入口，重点补边界断言。跨服务复用 `tests/acceptance/task_schedule/environment.py` 的真实 HTTP、隔离 PostgreSQL、Redis 和制品存储。触发、执行和投递分步有界等待。只用合成数据。性能、异常、并发均由自动化验证，[四个人工场景](schedule-snapshot-schema-and-tool-prompts.scenarios.md)只验证用户可见行为。

| 验证 | 回归入口与通过条件 |
|---|---|
| TC-01 · INV-01 | `contracts/test_scheduled_v2_contracts.py::TestSnapshotV4` 参数化四入口和全禁键，含合法枚举、混合大小写、嵌套对象、数组、组合和 MCP 双字段。构建、序列化、加载保留名称及说明。 |
| TC-02 · INV-01/02 · NFR-SEC-01、NFR-COMPAT-01 | `agent_worker/test_scheduled_v2_snapshot.py` 保留 `test_snapshot_never_embeds_model_secrets`。反查模型、Agent、MCP 头与元数据、非 schema frontmatter、policy/context、实参、伪路径和属性内部禁键。永久拒绝，旧版、超限、哈希篡改仍失败。合法旧输入按原落库 JSON 逐字节、哈希和字节数对照。 |
| TC-03 · INV-05 | `console_skill/test_import_api.py`、`console_internal/test_scheduled_v2_admission_materials.py`、Worker `test_scheduled_v2_drafts.py`、`test_scheduled_v2_confirm.py`。合成 Skill 导入后保留同名声明，用唯一合成值检查泄漏，避免把合法字段名当作泄漏。对照跟随授权与显式清单。检查预检无副作用、确认重检、依赖变更、并发确认、拒绝重放、提醒和固定技能。 |
| TC-04 · INV-02/06/07 · NFR-PERF-01 | Worker `test_scheduled_v2_fire.py`、`test_scheduled_v2_lifecycle.py`、`test_schedule_channel_admission.py`、`test_schedule_precheck_batch.py`。同修订先成功、加入同名声明后再次成功，另验旧失败恢复、下一槽唯一执行、禁键零执行、契约漂移、授权变化、无效路由、空修订与双调度器。三种模式和 `PUSH/NONE` 均在查询会话关闭后消费修订，用 SQL 监听断言无补查。AGENTIC 用 `load_frozen_execution` 验证落库快照。 |
| TC-05 · INV-03 · NFR-OBS-01 | `test_schedule_bad_revision_isolation.py`、`test_scheduled_v2_observability_metrics.py` 及快照测试。日志区分同码的修订、物料与快照失败，核对历史错误码、Draft 与 Resume 修复动作。合成标记放入不合法的值、动态键和模板，检查异常、格式化日志、事件、审计、响应、快照和模型请求均不泄漏。合法声明无失败日志。 |
| TC-06 · INV-04 | `test_prompt_builder.py`、`test_prompt_unattended_contract.py`、`test_scheduled_v2_intent_tools.py`、`test_schedule_authoring_compiler.py`、`test_schedule_promotion.py`、`test_skill_tools.py`、`test_schedule_tool_policy.py`、`test_scheduled_agent_turn.py`。对照 §3.3 两主样本均严格下降、变体不增加，结构指纹和授权不变，保留原有短语与行为断言。 |
| TC-07 · INV-04 | 两组均含校验修复。固定模型、采样、权限、时区与输入，独立会话配对比较文案前后。覆盖提醒、固定调用缺参、开放判断、更新继承、提升、显式推送、ASYNC 一次确认、工作区、无人值守缺数据和无变化保留附件。记录每组样本数、路由正确率、首次参数通过率和成功率。参数通过率按应调用的样本计算，漏调计失败。任一回退均核实并修复，不能用脚本指定调用代替模型决策。 |

**TC-04 性能判据**　使用相同数据、环境与并发，复用 `scripts/verify_scheduled_task_hardening_baseline.py` 的单次、同用户突发、多用户突发和配额跳过口径。按处理槽归一化，成功与拒绝分组。用两版都能通过的同体量数据对照，避免将旧版快速拒绝与新版成功执行比较。长文本的返回字节和逻辑读须下降，短文本返回字节下降、逻辑读不增。全链路 SQL、事务、物料调用、共享块读取、WAL 和数据库耗时不增，P95/P99 不升，吞吐不降。另测字段数逐级加倍及近上限快照的构建、读回和提示装配。未实测或指标回退均不宣称达标。

## Spec Compliance Matrix

<details>
<summary>直接约束本次修改的规则与验证。applied 表示设计采纳，测试结果另验。</summary>

| Spec/Rule | 设计落点 | 验证 | 状态 |
|---|---|---|---|
| `snapshot/harness-snapshot#RULE-snapshot-001` | §3.1 全量非密冻结，§3.2 只精简查询 | TC-01、TC-02、TC-04 | applied |
| `snapshot/harness-snapshot#RULE-001` | §3.3 宿主按能力装配，不改内核 | TC-06 | applied |
| `snapshot/harness-snapshot#RULE-002` | §3.3 冻结语言和记忆保持 | TC-06 | applied |
| `secret/harness-secret#RULE-secret-001` | §3.1 凭据与参数名区分 | TC-02、E-01 | applied |
| `secret/harness-secret#RULE-001` | §3.1 不泄漏事件与审计 | TC-05 | applied |
| `logging/harness-log#RULE-log-001` | §3.1 安全单行字段 | TC-05 | applied |
| `auth/harness-auth#RULE-auth-001` | §3.1 当前有效授权决定材料 | TC-03 | applied |
| `worker/harness-worker#RULE-worker-001` | §3.2、§3.4 读列收窄，锁与事务不变 | TC-04、S-02 | applied |
| `worker/harness-worker#RULE-003` | §3.3 投递与业务分开 | TC-07、S-01 | applied |
| `worker/harness-worker#RULE-006` | §3.4 每次 Fire 重验契约 | TC-04 | applied |
| `worker/harness-worker#RULE-009` | §3.3 冻结路由和调用权限 | TC-06 | applied |
| `worker/harness-worker#RULE-011` | §3.4 最新可信预览和真实动作 | TC-03、B-02 | applied |
| `worker/harness-worker#RULE-016` | §3.3 更新继承投递 | TC-07 | applied |
| `artifact/harness-skill#RULE-001` | §3.3 目录截断与检索保持 | TC-06 | applied |
| `artifact/harness-skill#RULE-004` | §3.1 保留调用声明 | TC-01、S-01 | applied |
| `artifact/harness-skill#RULE-005` | §3.3 提交前参数检查 | TC-06 | applied |
| `artifact/harness-skill#RULE-007` | §3.3 按授权目标装配 | TC-06 | applied |
| `artifact/harness-skill#RULE-009` | §3.3 保留统一执行入口 | TC-06 | applied |
| `mcp/harness-mcp#RULE-mcp-002` | §3.1 认证头不豁免 | TC-02 | applied |
| `api/harness-api#RULE-api-001` | §3.1 封套、码和修复动作保持 | TC-05 | applied |
| `api/harness-api#RULE-001` | §3.4 真实用户确认及版本守卫 | TC-03、B-02 | applied |
| `api/harness-api#RULE-002` | §3.1 保留输入通道校验 | TC-03 | applied |
| `api/harness-api#RULE-003` | §3.4 预检无执行 | TC-03、S-01 | applied |
| `api/harness-api#RULE-004` | §3.4 确认重查 | TC-03 | applied |
| `api/harness-api#RULE-005` | §3.3 按契约起草 | TC-06、TC-07 | applied |
| `time/harness-time#RULE-time-001` | §3.2、§3.4 保留本地计划槽 | TC-04、S-02 | applied |
| `time/harness-time#RULE-001` | §3.3 区分新建和更新的时区 | TC-07 | applied |
| `time/harness-time#RULE-002` | §3.4 保留数据库时钟与租约 | TC-04 | applied |
| `time/harness-time#RULE-003` | §3.3 时区选择与标注不变 | TC-06 | applied |
| `arch/harness-arch#RULE-001` | §3.1 共享包不引用应用层 | TC-01 | applied |
| `test/harness-test#RULE-test-001` | §6 真实跨服务与人工验收 | TC-03、S-01 | applied |
| `test/harness-test#RULE-002` | §6 分阶段有界等待 | TC-04、S-02 | applied |
| `test/harness-test#RULE-003` | §6 预检、确认、漂移和导入往返 | TC-03、TC-04 | applied |

</details>
