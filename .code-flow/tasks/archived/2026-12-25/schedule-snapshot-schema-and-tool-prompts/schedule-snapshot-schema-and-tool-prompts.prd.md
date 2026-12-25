# PRD：定时任务快照校验误判修复与平台工具提示词治理

## 1. 文档控制

2026-12-25 · v0.1 · 草稿 · 待评审

**评审边界**：第 2–8 节确认范围、用户、验收和边界后再进入设计；本次只产出 PRD，不改代码。

## 2. 背景与目标

### 2.1 问题与证据

- 2026-12-25 16:07（北京时间），生产每小时定时任务（AGENTIC，`tools_allow=[]`）准入失败，错误码 `SCHEMA_INCOMPATIBLE`，任务进入 `NEEDS_ATTENTION`、`next_fire_at=null`；同一任务 15:07 用同一 Revision 10 成功。Worker 日志的精确失败路径为：

  ```text
  /skills[10]/frontmatter/invocation_contract/schema/properties/api_key
  ```

- 原因是 Skill `ioc-context` 0.2.4 在 15:30:51 更新生效后进入该 Agent 的有效 Skill 集合。`packages/contracts/src/muad_contracts/scheduling.py` 的 `_reject_secret_keys` 对整份 Snapshot 的所有字典键递归匹配禁键清单，把 JSON Schema `properties` 中的**合法参数名** `api_key` 误判为快照嵌入了密钥，导致准入失败。
- 任务 prompt 为 6732 字符、无 `{{...}}` 模板变量，低于 8000 字符上限；本次故障与 prompt 内容和长度无关。同一 Agent、同一 owner、同样 `tools_allow=[]` 的每日全窗汇总任务尚未触发，但会以同一原因失败；其他 follow-owner 的 AGENTIC 任务同样受影响。
- 临时缓解：每小时任务已通过 Update Draft → Confirm 生成 Revision 11，显式 `tools_allow` 仅允许 `xdr-rawlog-monitor`、`xdr-log-search-v6` 并恢复；这是绕过，不是平台根因修复。
- 附加问题：平台自身注入的通用工具描述（如 `task_tools.py` 的调度工具、`agent-tools/shared/execute.py` 的 `execute` 描述）存在多处重复的预览、渠道、确认规则，增加固定上下文占用和维护成本；需要与业务任务 prompt 明确分层治理。

### 2.2 目标与价值

| 维度 | 内容 |
|---|---|
| 核心目标 | 修复 Snapshot v4 密钥键校验对 JSON Schema 属性名的误判，保持真实密钥拒绝能力不变；同时对平台自身注入的固定工具提示词建立基线与去重治理 |
| 预期价值 | 合法的 Skill 参数 schema 不再阻断 AGENTIC 任务准入；无需逐个修改任务 `tools_allow` 或 prompt；降低平台工具描述重复与上下文开销 |

**成功指标**

| 指标 | 当前值 | 目标值 | 衡量方式 |
|---|---|---|---|
| 含 `api_key` 等合法 schema 属性名的 follow-owner 快照准入 | 永久失败 `SCHEMA_INCOMPATIBLE` | 通过准入并冻结 schema 声明 | contracts + Worker 集成回归、模拟 `ioc-context` 形状夹具 |
| 真实密钥键拒绝 | 拒绝 | 仍拒绝，测试覆盖不放宽 | 既有密钥回归 + 新增正向/反向矩阵 |
| 平台工具描述重复治理 | 多处重复规则，未量化 | 去重为单一来源；固定注入描述总量较设计阶段基线下降且无语义丢失 | 设计阶段基线与回归/评测结果 |
| 需要临时修改任务 `tools_allow` 的任务数 | 逐任务绕过 | 0（代码上线后 follow-owner 可正常准入） | 集成/生产验证 |

## 3. 用户与场景

- US-01（P0）：定时任务用户希望 Agent 的合法生效 Skill 带参数字段（含 `api_key`、`token` 等名称）时，任务仍能正常准入和触发，不被误判为密钥泄漏。
- US-02（P0）：安全管理员希望修复不放松平台密钥禁止规则，真实密钥字段/值仍无法进入 Snapshot。
- US-03（P0）：平台运维希望准入失败时有可定位到校验路径的原因，不必从截图和手工复现推断。
- US-04（P1）：平台维护者希望通用工具提示词去重、职责清晰，减少固定上下文占用，同时不改变工具路由与参数契约。
- US-05（P1）：任务维护者希望明确业务任务 prompt 与平台工具提示词的边界；本次不自动改写已有任务 prompt。

## 4. 功能需求与验收

### FEAT-01（P0）Snapshot 密钥校验识别 JSON Schema 属性名

- 在 `packages/contracts/src/muad_contracts/scheduling.py` 的 Snapshot 密钥键校验中识别 JSON Schema：`properties` 映射的**键名是属性/参数名声明**，不是密钥键。
- 适用所有被冻结的 schema 位置：Skill `frontmatter.invocation_contract.schema`（含嵌套 object/array/组合子 schema 的 `properties`）、`tools[].input_schema`、MCP `definitions` 中的 `input_schema`/`inputSchema` 及嵌套 schema。
- `properties` 中任何合法属性名（如 `api_key`、`apikey`、`auth_secret`、`authorization`、`password`、`secret`、`token`、`credential_json`）均不得触发密钥拒绝；需保留属性定义内部的递归校验。
- 非 JSON Schema 位置的禁键规则保持不变：`agent.runtime_config`、`model` 参数、`mcp` headers/非 schema definitions、Skill `frontmatter` 非 schema 字段、`policy`、`context` 等位置出现真实禁键仍拒绝。
- 不改变 Snapshot v4 的 schema version、字段形状和快照哈希口径；不新增数据库迁移。

**验收标准**

- [ ] `invocation_contract.schema.properties.api_key`（以及 `token/password/secret/authorization` 等所有禁键同名属性）作为参数名声明时，`TaskExecutionSnapshotV4` 校验通过，序列化后的快照仍包含该属性和描述。
- [ ] 嵌套 schema（object、array items、`anyOf`/`oneOf` 子 schema）的 `properties` 属性名同样不误拒；属性 schema 内容中的真实禁键仍拒绝。
- [ ] 不得简单跳过任意名为 `properties` 的字典键；必须仅对识别为 JSON Schema 的属性名映射做例外。
- [ ] 既有 `test_snapshot_never_embeds_model_secrets` 等真实密钥拒绝测试保持通过，并补充模型参数、Agent runtime_config、MCP headers、Skill frontmatter 非 schema 字段的反向断言。

### FEAT-02（P0）AGENTIC 准入、恢复与快照回归

- 覆盖 `tools_allow=[]` follow-owner 路径：Agent 生效 Skill 集合中含带合法 `schema.properties.api_key` 的 Skill 时，Draft preflight、Fire admission、Resume admission 均通过。
- 覆盖 Worker 的 `ScheduleAdmissionService`、`admission_request_from_revision`、`build_snapshot`、`load_schedule_snapshot` 全链路；验证 Snapshot 的 `snapshot_bytes`/`snapshot_hash` 自洽。
- 确认快照仍拒绝真实密钥，并且拒绝错误仍分类为永久 `SCHEMA_INCOMPATIBLE`（不放宽为临时错误）。
- 验收夹具不依赖生产数据、客户信息、真实 Skill 包或密钥；使用与 `ioc-context` 形状等价的最小 Skill fixture。

**验收标准**

- [ ] 最小复现回归：`tools_allow=[]`、生效 Skill 含 `api_key` 属性名时，Draft 预检和 Fire Admission 成功创建 Execution，不出现 `schedule_snapshot_invalid` / `FAILED_ADMISSION`。
- [ ] 同一 Revision 在修复后经 Resume 准入返回 `ACTIVE`，`next_fire_at` 正常重算；无需修改 prompt、Skill 包或显式 `tools_allow`。
- [ ] 反向回归：真实密钥键进入非 schema 位置时仍返回 `SCHEMA_INCOMPATIBLE` 且不创建 Execution。
- [ ] 修复上线后，follow-owner 的每日全窗任务可直接准入；当前每小时任务的 Revision 11 临时显式 `tools_allow` 不要求自动回滚，不把临时绕过当成验收。

### FEAT-03（P0）准入失败可诊断性

- `ScheduleSnapshotInvalid` 记录失败原因路径（如 schema 字段位置、校验分类），不记录密钥值或业务敏感内容；`schedule_admission_failed` 保留稳定错误码与 `permanent` 事实。
- `admission_request_from_revision` 的 Revision 解析/模板校验失败在日志中保留可定位原因，不只留下通用 `SCHEMA_INCOMPATIBLE`；对外仍使用稳定错误码，不泄漏原始异常细节或敏感数据。

**验收标准**

- [ ] 合法 schema 属性不再产生失败日志；真正密钥泄漏测试产生含失败路径的 warning，且日志无密钥值。
- [ ] 定时任务页面/API 仍能取得 `SCHEMA_INCOMPATIBLE` 及修复动作；内部日志/指标能区分“Snapshot 校验失败”“Revision 解析失败”“物料解析拒绝”。

### FEAT-04（P1）平台工具提示词基线与去重治理

- 范围仅限平台自己注入模型上下文的提示词资产：
  - Runtime/Worker 的工具定义与描述（如 `task_tools.py` 的调度/任务工具、`packages/agent-tools/src/muad_agent_tools/shared/execute.py` 的 `execute` 描述、`skill_tools.py` 的工具描述、Worker agentic 工具描述）；
  - 固定系统段（`packages/agent-core/src/muad_agent_core/prompt/builder.py` 回复语言/时区/技能目录段、`prompt/unattended.py` 无人值守契约段）。
- 先在目标宿主模式（交互式 AGENT 与定时 AGENTIC）记录基线与重复规则清单，再抽取共享规则单一来源，去除调度工具的预览/渠道/确认规则和 `execute` 通用策略的重复表述。
- 保留必要语义：工具何时使用、参数与必填规则、读写/确认边界、错误与安全提示；不改变工具名、schema、路由、权限、错误码和业务行为。
- 不修改 Skill 包正文/描述、Agent instructions、业务任务 prompt；不自动优化或重写已有任务 prompt。

**验收标准**

- [ ] 设计阶段固化修改前基线与重复清单；修改后工具描述文本与固定系统段的重复规则只保留单一维护来源，固定注入描述总量不高于基线并实际下降。
- [ ] 既有工具选择/参数校验/创建调度/执行链路回归和提示词装配测试全部通过；必要的模型评测无工具路由或任务成功率回退。
- [ ] 不新增配置项或平台设置；不改变 Skill 目录 `MAX_CATALOG_*` 的截断与提示口径；不在工具描述中写入平台凭据或隐藏实现细节。

## 5. 非功能需求

| 指标ID | 类型 | 要求 |
|---|---|---|
| NFR-SEC-01 | 安全 | 真实平台密钥键/值仍不得进入 Snapshot、日志或响应；新校验规则 fail-closed，禁止以广泛忽略 `properties` 键的方式绕过密钥扫描 |
| NFR-COMPAT-01 | 兼容性 | Snapshot v4 schema_version、字段、哈希与字节口径不变；不新增数据库迁移，不重写历史 Revision/Fire |
| NFR-OBS-01 | 可观测性 | 准入失败原因可定位到非密路径/分类；沿用 `schedule_admission_failed_total` 等现有指标，不新增敏感日志 |
| NFR-PERF-01 | 性能 | 密钥扫描保持线性、无额外 IO/网络/数据库访问；工具描述治理不增加每次调用往返 |

## 6. 范围与边界

| 类别 | 内容 |
|---|---|
| In Scope | Snapshot 密钥键校验的 JSON Schema 属性名误判修复；相关 contracts/Worker/Runtime 回归测试；失败日志可诊断性；平台自身工具/系统提示词的基线与去重治理 |
| Out of Scope | 自动改写/压缩已下发的业务任务 prompt；修改 `AgentTurnPayload.prompt` 8000 字符上限；修改 `ioc-context` Skill 的业务契约；把业务客户清单/卡片模板迁移到 workspace（由任务维护者另行评审）；新增 UI prompt 编辑器或字数预警；修改 Snapshot schema 版本 |
| 前置假设 | `ioc-context` 0.2.4 的 `api_key` 是合法 invocation 参数声明；生产临时 Revision 11 继续保留，代码修复验收另测 follow-owner 路径 |

## 7. 依赖、风险与开放问题

| 风险ID | 描述 | 影响 | 缓解 |
|---|---|---|---|
| RISK-01 | 为放过 schema 属性名而放宽密钥扫描 | 真实密钥可能进入 Snapshot | 按路径识别 JSON Schema，保留非 schema 全量反向测试与 canary |
| RISK-02 | 把任意 `properties` 字典一概跳过 | 误放真实配置中的密钥键 | 只对结构化 JSON Schema 校验路径生效；测试非 schema 的 `properties` 字典 |
| RISK-03 | 工具提示词压缩过度或改变路由表述 | 模型工具选择/参数正确率下降 | 先量基线、保留契约测试与小步评测；无收益/有回归则回退 |
| RISK-04 | 将 prompt 治理误做成自动改写任务 | 已验收业务任务行为漂移/审计困难 | 任务 prompt 明确 Out of Scope；每次配置变更仍走 Revision/Draft |

开放问题：是否在本需求中补充 Console 定时任务历史对 `SCHEMA_INCOMPATIBLE` 的本地化文案/失败详情展示？默认仅做服务端日志与内部可诊断性，不扩大 UI 范围；如需纳入，在评审时确认。

## 8. Existing Spec Constraints

| Spec/Rule | 约束 | 对范围/验收的影响 | 状态 |
|---|---|---|---|
| `snapshot/harness-snapshot#RULE-snapshot-001` | Snapshot 冻结依赖范围完整非密材料；`api_key` 等不得进入快照，真实密钥拒绝 | FEAT-01/02 必须区分 schema 属性名与真实密钥键，并保留密钥拒绝回归 | applied |
| `secret/harness-secret#RULE-secret-001` | 平台 Owner 密钥不得进入日志、审计、Snapshot、Prompt、API；Skill 自带业务配置/密钥不按平台密钥处理 | NFR-SEC-01；测试不因 schema 属性名拒绝合法 Skill，也不得泄漏真实密钥 | applied |
| `artifact/harness-skill#RULE-004` | 可执行 Skill 必须声明 `invocation_contract` 参数 schema | 合法 schema 的 `properties.api_key` 必须能被冻结；FEAT-01/02 的复现依据 | applied |
| `artifact/harness-skill#RULE-001` | 技能目录按 `MAX_CATALOG_*` 取前缀、超限整条丢弃并追加截断提示 | FEAT-04 不改技能目录上限/截断口径；隐藏技能需 `search_skills` 发现 | applied |
| `worker/harness-worker#RULE-006` | 每次 Fire 用当前 Skill 契约校验参数，契约缺失/不兼容为永久 admission 失败 | FEAT-01/02 修复不得把真实契约错误降为临时错误；日志需可定位 | applied |
| `worker/harness-worker#RULE-009` | Worker `execute(target=skill)` 经 `SkillExecutionRouter` 映射冻结 allowlist/schema/工具 | FEAT-02 验证 follow-owner 与显式 `tools_allow` 均保持工具路由与执行语义 | applied |

---

## 9. 附录：故障现象与过程数据

### 9.1 问题现象

- 2026-12-25 16:07（北京时间），生产定时任务「福建10客户 XDR 原始日志监控 · 每小时增量（误报不推）」页面显示：
  - 状态变为“需关注 / 需关注”，最近触发 `2026-12-25 16:07:00` 为“准入失败”，`准入失败` 列显示 `未知触发结果（SCHEMA_INCOMPATIBLE）`，`next_fire_at` 为空（`-`）；
  - 该任务此前 07:07–15:07 的整点触发均显示“已创建执行”。
- 同一 Agent、同一 owner 的每日任务「福建10客户 XDR 原始日志监控 · 每日全窗汇总（误报不推）」尚未触发，仍为 `ACTIVE`，计划下一次 `2026-12-26 08:50:00`；其配置同样为 `tools_allow=[]`，存在同样的潜在准入失败。
- 16:55、16:56（北京时间）多个 Worker 上连续出现同路径的 `schedule_snapshot_invalid`，说明不是单条 Fire 的偶发问题，而是 Agent 有效 Skill 集合变化后的共性问题。

### 9.2 复核数据（生产只读查询结果）

| 对象 | 关键事实 |
|---|---|
| 每小时任务 | `schedule_id=81f7ce0f-5b5b-45bc-a984-553ef1d48569`；`agent_id=29bea5cf-4fe7-4a5c-b547-ee2a0356894f`；`status=NEEDS_ATTENTION`；`config_version=10`；`current_revision_id=53f2264a-ff00-469b-bfdf-2b9473ebadc1`；`attention_reason=SCHEMA_INCOMPATIBLE`；`attention_since=2026-12-25 08:07:00.296931+00:00`；`next_fire_at=null` |
| 每小时任务 Revision 10 | `revision_no=10`；`mode=AGENTIC`；`payload_kind=AGENT_TURN`；`recurrence_kind=CRON`；`cron_expr=7 * * * *`；`timezone=Asia/Shanghai`；`delivery_intent=NONE`；`prompt_chars=6732`；`payload.tools_allow=[]`；`preflight.dispatch_check.status=PASSED`；`checked_at=2026-12-24T03:22:17.323841+00:00`；`snapshot_bytes=77444`；`dependencies` 含 21 个当时生效 Skill，**不含**后加入的 `ioc-context` |
| 每日全窗任务 | `schedule_id=7ecb3033-2679-4b38-a26c-fd02212e220f`；`status=ACTIVE`；`config_version=6`；`current_revision_id=b54e75a1-f2f1-4da0-a9ce-a295af2451f7`；`revision_no=6`；`cron_expr=50 8 * * *`；`prompt_chars=4606`；`payload.tools_allow=[]`；`next_fire_at=2026-12-26T00:50:00+00:00`（北京时间 08:50） |
| 触发记录 | 16:07 Fire `3619571f-dcae-4f74-91b8-a3cb7cb14cb2`：`FAILED_ADMISSION`，`admission_error_code=SCHEMA_INCOMPATIBLE`，`schedule_revision_id=53f2264a-...`，`execution_id=null`；15:07 及更早整点 Fire 为 `EXECUTION_CREATED`，同一 Revision 10 |
| 触发问题的 Skill | `skill_id=1efdbe7e-2981-4105-b576-37dc2ecc62df`，`key=ioc-context`，`enabled=true`，`update_time=2026-12-25T07:30:51.270057+00:00`（北京时间 15:30:51，处于 15:07 成功与 16:07 失败之间）；`artifact_id=d5917b3f-e603-4937-ac37-b64f639bd542`，`version=0.2.4`，`artifact_create_time=2026-12-24T15:19:09.840909+00:00` |
| 问题 Schema 字段 | `invocation_contract.schema.properties` 含 `api_key`（`type=string`，描述指向 `--api-key-file` / `IOC_CONTEXT_API_KEY`），另含 `api_key_file`、`auth_url`、`base_url` 等参数声明；查询结果中带 `api_key` schema 属性的有效 Skill 只有 `ioc-context`；目标 Skill `093c0df9-1907-4c23-a1f8-628d80529e5d`（`security-incident-followup-card`）无该属性，不是触发者 |
| Prompt 核对 | `prompt_chars=6732 < 8000`；`{{` / `}}` 出现 0 次；无白名单外模板变量；无禁用键名；`prompt_window={"kind":"DAY","offset":0}` 合法 |

### 9.3 Worker 日志关键片段

```text
2026-12-25T08:07:00.410Z ... schedule_snapshot_invalid |
  reason="1 validation error for TaskExecutionSnapshotV4
  Value error, snapshot must not embed secrets:
  /skills[10]/frontmatter/invocation_contract/schema/properties/api_key
  ..."

2026-12-25T08:07:00.426Z ... schedule_admission_failed |
  tenant_id=default schedule_id=81f7ce0f-5b5b-45bc-a984-553ef1d48569
  admission_error_code=SCHEMA_INCOMPATIBLE permanent=True
  status=NEEDS_ATTENTION
```

同类 `schedule_snapshot_invalid` 在 `2026-12-25T08:55:41Z`、`08:55:50Z`、`08:55:57Z`、`08:56:15Z`、`08:56:28Z`（北京时间 16:55–16:56）于多个 Worker Pod 重复出现，路径相同。

### 9.4 临时缓解与后续验证状态

- 通过 Worker 内部 Draft → Confirm 路径，将每小时任务从 Revision 10 更新为 Revision 11（`config_version=11`），仅把 `payload.tools_allow` 改为显式允许两个 XDR Skill：

  ```text
  SKILL:59b2de49-f006-4f86-bcf4-686526322d9e:execute_skill  (xdr-rawlog-monitor)
  SKILL:53eae07e-f0d5-481c-b8de-916d8f09c84f:execute_skill  (xdr-log-search-v6)
  ```

- 临时更新结果：`draft_id=2e93818b-64a7-4852-aa9d-f56ada5bcfb1`，`draft_hash=sha256:fb3348416d66f40b9c493ca7dbb077e1fbd24c764ef6db901648434425a639c8`；Confirm 返回 `status=NEEDS_ATTENTION, revision_no=11, config_version=11, next_fire_at=null`；随后 Resume 返回 `status=ACTIVE, config_version=11, next_fire_at=2026-12-25T10:07:00+00:00（北京时间 18:07:00）, admission_error=null`。
- 页面复核：每小时任务已恢复“启用中”，下次触发 `2026-12-25 18:07:00`；最近触发仍保留历史 `16:07:00 准入失败`。18:07 这一轮实际 Fire/Execution 结果以后续生产实测为准，不在本 PRD 编写时假定成功。
- 临时缓解的边界：只绕过当前每小时任务的 Agent 全量 Skill 冻结，不修复平台误判；每日全窗任务仍未修改，其他 follow-owner 任务仍受同一问题影响。正式验收以 FEAT-01/02 的 follow-owner `tools_allow=[]` 路径通过为准。

文档结束
