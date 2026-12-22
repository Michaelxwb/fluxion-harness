# 高危 skill 域档位审核 — 独立走读报告 v2

**走读对象**：分支 `feat/high-risk-skill-scoped-adjudication`（HEAD `80607d28`）
**对比基线**：GitHub `main` = `092606a1`（本分支 merge-base）
**起点**：`7179fbe795f37ec3631011952cee35d082ce15ad` 之后
**日期**：2026-12-21
**说明**：本次为**全新独立走读**，未参考 `.diff-walkthrough.md`、`.issues.md` 或任何既有走读结论；问题编号从头开始。旧报告保留不动，本文件是独立第二视角。

---

## 0.1 核实与修复状态（2026-12-21 逐项复核）

逐条对照代码与既有测试核实，结论：**F1–F19 均为真实存在或真实漂移**，已按各条给出的选项处理；**F20 为信息项**。其中 **F8、F11 经核实属“防御性代码 / 既定语义”，按报告允许的文档化路线处理、不改行为**（理由与证据见下）。测试：审核内核 `tests/agent_core/adjudication` 444 passed / 8 skipped；runtime `test_run_effective_risk` / `test_adjudication_high_risk_fail_closed` / `test_adjudication_policy_domain` 全绿；worker 依赖 DB 的集成用例本机无库而 skip。

| 编号 | 结论 | 处理 |
|---|---|---|
| F1 | ✅ 真实·设计限制 | 按报告选项文档化：runbook 增「已知限制（F1）」，说明 `command_text` 仅覆盖 skill/script/command，MCP 结构化参数不入文本 |
| F2 | ✅ 真实·SQL 分叉 | 新建 `muad_agent_core/adjudication/effective_risk.py` 收纳 `RAISE_EFFECTIVE_RISK_SQL`（带 tenant 作用域）作单一来源；runtime 补 `tenant_id` 传参；worker 复用；更新测试 |
| F3 | ✅ 真实·文档矛盾 | PRD Q2 措辞改为「默认 `normal`（可显式选 `high`）」 |
| F4 | ✅ 真实 | 继承查询改 `ORDER BY start_time DESC NULLS LAST, id DESC` |
| F5 | ✅ 真实·文档 | runbook 区分「档位键」与「通路键」，并写明非法档位键 fail-closed |
| F6 | ✅ 真实·注释 | run_service 注释改为回退 `AdjudicationConfigResolver.resolve()` |
| F7 | ✅ 真实·注释 | `0071` 头注释改为「接在 0070 之后」 |
| F8 | ➖ 误报/防御代码 | 分支仅在生产链路被 `validate()` 兜底不可达；但 `scan_task_payload` 显式支持未校验 settings，`test_task_preflight_risk.py:52-55` 正断言该分支；报告第二部分已自证非缺陷。**保留不改** |
| F9 | ✅ 真实·口径不一 | runtime `_is_skill_context_call` 改 `skill_key is not None`（与 worker 同口径，fail-safe） |
| F10 | ✅ 真实·可观测性 | `AdjudicationDiagnostic` 增 `heuristic` 字段，`_apply/_audit_meta` 注入，落 `diagnostic_json`；补测试 |
| F11 | ➖ 既定语义 | `MODE_TASK=OFF` 作为任务通道总开关，本就覆盖 SKILL/BATCH（`test_mode_task_off_*` 守护）。按报告选项 b **文档化澄清、不改行为**（改 `probe.domain` 会破坏 kill-switch 并弄挂既有测试） |
| F12 | ✅ 真实·续跑丢失 | AGENTIC 父 Run 抬升改为持久化：`_TaskScopeAdjudicationPolicy.persist_effective_risk` 写 `run_record.effective_risk`，run.py 续跑读回（`READ_EFFECTIVE_RISK_SQL`），与 runtime/SKILL 同 SQL |
| F13 | ✅ 真实·可观测性 | skill 与 agentic 两处 fail-open 补 `adjudication_decisions_total{decision=execute_unreviewed,skip_reason=backend_unavailable}` |
| F14 | ✅ 真实·UX | 新增 `task_delivery_command_blocked / _sandbox_unavailable / _task_command_blocked` 文案并映射（YAML 已加载校验） |
| F15 | ✅ 真实·fail-open | `from_env` 非法/空 `MODE` 改 fail-closed（ENFORCE）+ WARNING；补测试 |
| F16 | ✅ 真实·指标口径 | 无人值守 review 记 `decision=block`（非 review）；补测试 |
| F17 | ✅ 真实 | `normalize_risk` 去空白 + 小写不敏感；补测试 |
| F18 | ✅ 真实·漂移 | skills.ts 注释改 fail-safe `high`；`.env.example` 后端值小写 `mcp` |
| F19 | ✅ 真实·合规可观测 | 新增 `adjudication/startup.py`，runtime/worker `main` 启动后 `emit_startup_snapshot`（结构化日志 + 宽松档启动指标）；补测试 |
| F20 | ℹ️ 信息项 | 无需单独修复；相关注释已在 F11 处顺带澄清 |

> 变更文件一览：`packages/agent-core/src/muad_agent_core/adjudication/{settings,policy,domain_resolver,audit,metrics,__init__}.py`、新增 `.../effective_risk.py`、`.../startup.py`；`apps/agent-runtime/.../{run_effective_risk,executor,run_service,main}.py`；`apps/agent-worker/.../{skill_command_adjudication,agentic/tools,agentic/run,delivery/messages,task_command_preflight,main}.py`；`config/api-messages.yaml`、`.env.example`、`docs/operations/adjudication-backend-integration.md`、PRD、`migrations/versions/0071_adjudication_consolidated.py`、前端 `skills.ts`；对应测试。

---

## 0. 范围校准

- `7179fbe..HEAD --not github/main` = **49 个提交**：44 个需求提交 + 5 个复核修复提交（`147288cb`、`6e65e522`、`530db2b1`、`db06bf6e`、`80607d28`）。
- 唯一改动文件：**生产 66 个、测试 97 个、迁移 2 个、docs/e2e 3 个**（含 `e2e/support/list-layout-fixtures.ts`）。
- `7179fbe..HEAD` 另含 138 个已并入 `github/main` 的 mainline 提交，不在本次走读范围；`7179fbe` 及之前的 command-inspector 工作也不在范围。

**验证方式**：
- 本机 `.venv` 实跑完整审核内核测试集（用 `PYTHONPATH=packages/message-delivery/src` 补上未安装的本地包）：**435 passed, 8 skipped**（含前端契约测试）。
- 依赖 PostgreSQL 的用例（迁移、审计写、Console API、worker 端到端）本机无 DB，标记 skip，归 CI/acceptance。
- 对关键不变量做了运行时实测（入口默认矩阵、冻结往返、迁移单头、resolver 行为）。

---

## 1. 实现全景

| 主题 | 代码落点 |
|---|---|
| 配置解析与默认 | `adjudication/settings.py`（`from_env`/`parse`/`frozen_payload`/`validate`/`effective_mode`/`settle`）、`resolver.py` |
| 判定核心 | `adjudication/policy.py`（`_mode`/`_triggered`/`_skip_not_high_risk`/`_adjudicate`/`_apply`/`evaluate_text`） |
| 域与风险 | `adjudication/domain_resolver.py`、`adjudication/skill_command.py`、`adjudication/contracts.py` |
| 指标 | `adjudication/metrics.py`（`adjudication_decisions_total{decision,skip_reason,risk_level}`） |
| worker 通道 | `application/agentic/tools.py`、`application/skill_command_adjudication.py`、`application/task_command_preflight.py`、`worker/executor.py`、`worker/agentic_skills.py` |
| runtime 侧 | `application/executor.py`（`_RunScopeAdjudicationPolicy`）、`run_service.py`（冻结/恢复）、`run_effective_risk.py`、`audit_batcher.py`/`audit_writer.py` |
| Console | 后端 `skill_service.py`/`api/skills.py`/`resolve_service.py`；前端 `skill-management/*` |
| 迁移 | `0071_adjudication_consolidated.py`、`0072_skill_risk_and_run_effective_risk.py` |

---

## 2. 核心机制核对（均给出 file:line）

### 2.1 优先级链

`policy.py:175` 的 `_mode()`：

1. 全局 `MODE=OFF` → `OFF`（总闸，任何 Run high 都跳不过）；
2. 否则取域档位（显式优先、缺省继承全局）；
3. `forced_high`（本次 high 或 Run `effective_risk=high`）且域档位不是 OBSERVE → 升 `ENFORCE`。

与 PRD §4.3、设计 RULE-D1 一致；OBSERVE 例外成立（S-09）。

### 2.2 三入口默认值

实测（`.venv`）：

```
bare AdjudicationSettings()      mode=ENFORCE  unavail=FAIL_CLOSED  skill=ENFORCE
parse({})                        mode=ENFORCE  unavail=FAIL_CLOSED  skill=ENFORCE
from_env({})                     mode=OBSERVE  unavail=FAIL_CLOSED  skill=HIGH_RISK_ONLY
```

`from_env` 的「部署默认」只由**档位键**（`MODE`/`MODE_*`，见 `settings.py` 的 `_SCOPING_ENV_KEYS`）触发关闭：只设 `BACKEND`/`SO_PATH` 等通路键时仍保持 `OBSERVE + skill HIGH_RISK_ONLY`。实测矩阵：

```
{}                                  → global=OBSERVE  skill=HIGH_RISK_ONLY
{BACKEND:so}                        → global=OBSERVE  skill=HIGH_RISK_ONLY
{SO_PATH:/x}                        → global=OBSERVE  skill=HIGH_RISK_ONLY
{MODE:ENFORCE}                      → global=ENFORCE  skill=ENFORCE
{MODE_SKILL:OFF}                    → global=OBSERVE  skill=OFF
```

冻结往返：`from_env({}).frozen_payload()` 经 `parse` 还原后与源设置相等（实测 `equal=True`），键为 `schema_version/adjudication_mode/mode_*/on_unavailable/backend/*_path/*_timeout`。

### 2.3 风险模型

- `domain_resolver.py`：`execute + target=skill` → skill 域、取 `skill_risk`；否则 `effective_risk` 粘性优先，再按通道；`normalize_risk` 对未知/缺失一律 high。
- worker 侧 `agentic/tools.py:469-480` 把 `load_skill`/`read_skill_resource` 也纳入 `_is_skill_call`，抬升用 `normalize_risk(self._skill_risk(call))`（缺失→high），修复了「读高危 skill 后父 Run 仍 normal」的缺口；行为由 `test_task_scope_risk_raise.py` 覆盖。
- runtime 侧 `executor.py` 的 `_is_skill_context_call` 对 execute/load_skill/read_skill_resource 一律抬升，未知 skill → high。

### 2.4 settle 与指标

`settings.py` 的 `settle`：OFF 放行、OBSERVE 只记录、ENFORCE/HIGH_RISK_ONLY 按 FAIL_CLOSED/REQUIRE_HUMAN/FAIL_OPEN 收敛；`risk` 形参预留不用（过滤在触发层）。`policy.py:237` 的 `_skip_not_high_risk` 已移到 `_triggered` 之后，只对「本会送审」的调用记 `not_high_risk_skill`，指标不再被只读/非外部调用稀释。`_apply` 的 FAIL_OPEN 记 `skip_reason=backend_fail_open`，与「空串=真实送审」区分。

### 2.5 快照与续跑

`run_service.py` 冻结 `adjudication.frozen_payload()` 与 `skill_catalog_json`；执行期 `executor.py` 用冻结值并 `validate()`；未携带时回退 `AdjudicationConfigResolver.resolve()`。续跑继承 `run_effective_risk.py:47-62` 按 `tenant+conversation` 取最近一条 `effective_risk` 非空记录，抬升 SQL 只升不降。

### 2.6 通道行为

- worker 任务命令送审 `skill_command_adjudication.py`：`MODE_TASK=OFF` 只早退**非高危**（`effective_risk != "high"`），Run high/高危 skill 仍送审；审计落 `tool_call_audit`。
- 建单预扫 `task_command_preflight.py`：OFF/OBSERVE 放行，ENFORCE 命中 heuristics 拒建；`AGENTIC` skill 未定按 normal 兜底。
- 高危隔离 `worker/executor.py`：先抬升→送审→`sandbox_mode == "bwrap"` 门禁，独立于审核档位。
- 送审文本与执行 argv 同源（`frozen_argv(task)`），审跑一致。

### 2.7 Console 与迁移

- Risk 写入：非法值 400（`AppError`，`skill_service.py`），ADMIN 才可改标（前后端一致）；审计带前后值；导入缺省 normal（`_validated_risk_level`）。
- Risk 读取：`_risk_level_of` 缺失/非法 → `high`（fail-safe），与运行期同口径；前端 `RiskBadge.normalizeSkillRisk` 同口径，但 `skills.ts:27` 注释与此相反（见 F18）。
- 迁移：`0067→…→0072` 单头（实测 heads=`0072`）；`0071` 补 `mcp_server.capabilities`、审计三列 + `(tenant_id, adjudication_decision)` 索引、`run_record.unattended`；`0072` 加 `skill.risk_level NOT NULL DEFAULT 'normal'`、`run_record.effective_risk`、`tool_call_audit.risk_level`，downgrade 对称。

---

## 3. 发现的问题

> 以下均为本次独立复核新观察到、且已用代码或实测确认的项。

### F1（中·设计风险）非命令型外部工具一律判「意图不可判」，且送审载荷不含参数

- **位置**：`adjudication/skill_command.py:133-140` 非 skill 分支只读 `arguments["command"]`；`tools/pipeline.py:102` 的 `ToolDefinition.command_field` **没有被 `prepare` 读取**（`PreparedToolCall.command_field` 只在 skill 执行路径由 runtime/worker 设置），即声明式字段对普通工具无效；`adjudication/contracts.py` 的 `AdjudicationRequest` 只有 `command_text`，**没有 arguments**；`policy.py` 在 `intent_unknown` 时直接拒绝/转人工，不调用后端。
- **现象**：MCP/HTTP 类外部写工具若参数字段不叫 `command`，在 ENFORCE 下：无人值守直接拒，交互态给人工的空 `command_text`，审核后端看不到任何参数。
- **影响**：要么高危工具不可用，要么人工/模型审核在「盲审」；这与「每一条待审命令都有可审文本」的初衷有偏差。
- **建议**：对非 skill 工具用声明的 `command_field` 或把关键参数序列化成可审文本；若维持现状，在设计/runbook 明确该限制与影响面。

### F2（低-中·一致性）两处 `effective_risk` 抬升 SQL 分叉

- **位置**：runtime `run_effective_risk.py:27-45`（`WHERE id = :run_id`，**无 tenant**）vs worker `skill_command_adjudication.py:116-133`（带 `tenant_id`）。
- **影响**：`id` 是全局唯一 UUID，实际不可越权；但两套同义 SQL 易漂移，缺防御纵深。
- **建议**：把抬升下沉为共享函数，参数统一带 tenant。

### F3（中·文档矛盾）PRD Q2 与 Q4/设计/代码冲突（导入默认风险）

- **位置**：`.prd.md:168` 写「之后单独导入的按高危打标」；`.prd.md:170` Q4 写「导入默认建议 normal」；设计 §3.4.1 与代码（`skill_service._validated_risk_level` 缺省 normal）都是 normal。
- **影响**：读者会以为新导入默认 high，实际默认 normal，可能导致高危工具漏标。
- **建议**：以 Q4/代码为准修正 Q2 措辞（存量 normal；新导入默认 normal、可显式标 high）。

### F4（低）续跑继承查询未显式 `NULLS LAST`

- **位置**：`run_effective_risk.py:60` `ORDER BY start_time DESC, id DESC`。
- **现象**：PostgreSQL 中 `DESC` 默认 NULLS FIRST；若历史行 `start_time` 为 NULL 且带 `effective_risk`，会被优先选中。
- **影响**：当前 `effective_risk` 是 0072 新列、且 Run 创建即写 `start_time`，实际不会触发；属健壮性隐患。
- **建议**：显式 `NULLS LAST` 或改按 `create_time` 排序（同时解决排序字段与现索引不匹配）；`start_time` 在模型中可空（`infrastructure/models/runtime.py:487`）；现有索引 `ix_run_record_conversation_create_time`（`runtime.py:409`）是 `(conversation_id, create_time DESC)`，不覆盖 `(tenant_id, conversation_id, start_time DESC)`，查询会扫描+排序；同 `start_time` 时按随机 UUID 排序，「最近」也不保证。

### F5（轻微·文档）runbook 默认值口径与当前实现不一致

- **位置**：`docs/operations/adjudication-backend-integration.md:194`「部署未配置任何 `MUAD_ADJUDICATION_*` 时…」。
- **现象**：实现只由**档位键**（`MODE`/`MODE_*`）判断；「只设 `BACKEND`/`SO_PATH`」仍走部署默认，与「任何 `MUAD_ADJUDICATION_*`」的措辞不符。
- **建议**：改为「未配置任何档位键（`MODE`/`MODE_*`）」。

### F6（轻微·注释）runtime 注释仍写 `from_env`

- **位置**：`run_service.py:4144`「执行器边界回退 from_env」。
- **现象**：`executor.py` 实际回退 `AdjudicationConfigResolver.resolve()`。
- **建议**：改注释，避免误导。

### F7（轻微·注释）`0071` 文件头注释与 `down_revision` 相左

- **位置**：`migrations/versions/0071_adjudication_consolidated.py:24`「接在 main 的 0067 之后」，下一行 `down_revision="0070"`（括号内有解释，首句易误读）。

### F8（低）建单预扫的 `HIGH_RISK_ONLY` 分支不可达 + 自定义 `command_field` 的 argv 提取不精确

- **位置**：`task_command_preflight.py:64`（`mode is HIGH_RISK_ONLY`，但 `validate` 禁止 task 域配该档位，分支实为死代码）；`:42` 的 argv 提取只认 `--command/--cmd`，声明式自定义字段在 argv 里不会被单独抽取——不过 `_scan_section:109-121` 对顶层 `command_field` 与 `script/command/input` 字段已扫描，且 argv 整串也会扫（宁严勿漏），实际无漏检（复核代理「具名参数漏检」的说法不成立）。
- **影响**：无安全漏洞；存在死代码与口径不精确。
- **建议**：删除死分支；预扫尽量复用运行期的 `command_field` 解析。

### F9（轻微）`skill_key` 类型校验 runtime/worker 不一致

- **位置**：runtime `executor.py:3240-3242` 要求 `isinstance(..., str)`；worker `agentic/tools.py:474-476` 的 `_is_skill_call` 只要求非 None。
- **影响**：非字符串 `skill_key` 时 runtime 不抬升、worker 抬升 high；正常工具 schema 不会出现，属边界不一致。

### F10（中·可观测性）`heuristic_hit` 只进日志，未落审计

- **位置**：`policy.py:360-369`（命中只 `logger.info`），`_apply`/`_intent_unknown_decision` 生成的 `AdjudicationDiagnostic` 无 heuristic 字段；设计 D-5、PRD FEAT-10 均要求「记审计诊断/日志」。
- **现象**：OBSERVE/影子期无法从审计统计 heuristics 命中率，只能翻日志。
- **影响**：上线前评估「heuristics 能否兜住高危命令」缺少持久数据。
- **建议**：在 `AdjudicationDiagnostic` 增加 `heuristic`（`block/review/null`）并随审计落库，指标仍保持不新增标签。

### F11（中-高）`MODE_TASK=OFF` 会绕过 `MODE_SKILL=ENFORCE`（SKILL/BATCH 任务）

- **位置**：`skill_command_adjudication.py:263-267` 的早退用 `effective_mode("task")`，而 `probe` 之后确定的实际域是 `skill`（`:268-276`）；该前缀早退**连审计都不写**（`_write_audit` 在其后 `:296`）。
- **已排除其他门**：核实 `worker/executor.py::_run_skill`（`:452-468`）全程只有这一道 `command_adjudicator` 审核门，其后的只有隔离门禁（仅 high skill 生效）与 result contract，不存在第二道 task gate——因此放行是真实的。
- **现象**：同时配 `MODE_TASK=OFF`、`MODE_SKILL=ENFORCE` 时，SKILL/BATCH 任务的 **normal** 命令在早期就被 task-域 OFF 放行，skill 域的 ENFORCE 不生效；反向（`MODE_SKILL=OFF`、`MODE_TASK=ENFORCE`）则仍会审。高危 skill/Run 因 `effective_risk != "high"` 守卫仍审，故不突破 RULE-D1「high 不可被 OFF 跳过」的核心不变量。
- **影响**：两个档位同时存在时语义不对称；运维以为「只关任务通道」，实际把 skill 域的强制审核也关掉了（高危仍审，normal 不审）。
- **建议**：早退改用 `probe.domain` 的档位，或在设计/PRD 明确「`MODE_TASK=OFF` 覆盖通道内所有执行（含 SKILL/BATCH）」。

### F12（中）worker AGENTIC 父 Run 的抬升只存内存，Human 挂起/崩溃续跑会丢失

- **位置**：`agentic/tools.py:501` 的 `_raise_local_risk` 只改 `self.effective_risk`；恢复时 `_frozen_effective_risk`（`tools.py:411-427`）只读快照里的初始 `effective_risk`。对比 runtime `executor.py:396` 明确「续跑/恢复时从 `run_record.effective_risk` 读回」，SKILL 通道也会 SQL 持久化。
- **现象**：AGENTIC 任务里加载高危 skill 触发 Human 审核而挂起，恢复后父 Run 的风险回到初始值，后续命令不再被强制送审。
- **影响**：人工审核链路上出现「恢复即降级」的窗口，且与 runtime/SKILL 两个通道不一致。
- **建议**：AGENTIC 父 Run 抬升同样落 `run_record.effective_risk`，恢复时读回；或把父 Run 的抬升写进 `execution_snapshot_json`。

### F13（低-中·可观测性）未配置审核官时 normal 放行不留审核诊断/指标

- **位置**：`agentic/tools.py:505-509`、`skill_command_adjudication.py:157-164` 的 fail-open 分支直接返回 base/allow，不写审核审计、不记 `adjudication_decisions_total`。
- **影响**：无法从审计/指标统计「因缺审核官而放行」的调用量，部署缺 MCP `COMMAND_ADJUDICATOR` 时容易被忽略（只在启动打一次 WARN）。
- **建议**：fail-open 分支记 `decision=allow, skip_reason=backend_unavailable` 之类标签（审计+指标），保持可观测。

### F14（轻微·UX）审核/沙箱错误码没有专用文案

- **位置**：`worker/delivery/messages.py` 的 `_failure_reason` 只识别 `ARTIFACT_TOO_SMALL`/`SKILL_OUTPUT_CONTRACT_VIOLATION`/`SKILL_EXECUTION_FAILED`；`COMMAND_BLOCKED`、`SANDBOX_UNAVAILABLE`、`TASK_COMMAND_BLOCKED` 落到通用失败文案。
- **影响**：用户只看到「失败」，不知道是被审核拒绝还是沙箱不满足，难以自助处理。
- **建议**：补三条文案（中英），区分「需人工审核/被拒」「高危需 bwrap 沙箱」「建单被预扫拒绝」。

### F15（中·fail-open）`from_env` 非法 `MODE` 静默回落 `OBSERVE`

- **位置**：`settings.py:196-198` 用 `_coerce(AdjudicationMode, ..., AdjudicationMode.OBSERVE)`，`_coerce`（`:239-245`）吞掉 `ValueError` 返回默认值，**无告警**；而 `parse` 对非法档位回落 `ENFORCE`（`:149-159`）。
- **现象**：`MUAD_ADJUDICATION_MODE=enforce`（大小写）、`ENFORCE `（尾空格）或拼写错误时，部署静默变成「只观察不拦」，与「快照非法→严格」方向相反。
- **影响**：上线时一个配置笔误就会让审核不生效，且只有看指标才发现。
- **建议**：全局 `MODE` 非法值改为 fail-closed（`ENFORCE`）或至少 `WARNING` 日志；补「非法 MODE」用例。若保留 OBSERVE 回落，至少要在 runbook 写明「env 非法值 fail-open、与快照 `parse` 的 ENFORCE 相反」这一不对称。

### F16（低-中·指标口径）无人值守拒绝被记成 `review`

- **位置**：`policy.py:449-455`：先 `_record_decision(decision="review")`，再在 `self.unattended` 时返回 `COMMAND_BLOCKED`。
- **现象**：命令实际被拒（block），指标却记 `decision="review"`；`_intent_unknown_decision` 的同类场景记 `block`，两处口径不一致。
- **影响**：告警/看板把「已拒绝」计为「待人工」，review 量与拒绝量都失真。
- **建议**：无人值守时记 `decision="block"`（或加 `skip_reason="unattended_deny"`），并有断言覆盖。

### F17（轻微）`normalize_risk` 大小写/空白敏感

- **位置**：`domain_resolver.py:31-33` 仅接受精确 `high`/`normal`。
- **现象**：`"NORMAL"`、`" high"` 会被升为 `high`（fail-safe 方向）；正常写入路径已校验小写，仅脏数据/手改 SQL 触发。
- **建议**：`risk.strip().lower()` 后再判定，或加 DB CHECK；若维持现状，PRD/设计「二值 `high/normal`」需注明仅接受小写字面量（大写/带空白会被静默升为 high）。

### F18（轻微·文档/注释漂移）前端注释与示例配置和 fail-safe 口径相反

- **位置**：
  - `apps/console-platform/frontend/src/modules/skill-management/services/skills.ts:27` 注释写「旧接口缺失时按 normal 展示」，而实际渲染入口 `RiskBadge.tsx:6-8` 的 `normalizeSkillRisk` 对缺失/非法值一律返回 `high`（与后端 `_risk_level_of`、运行期 fail-safe 同口径）。
  - `.env.example:246` 的示例注释写 `# MUAD_ADJUDICATION_BACKEND=MCP`（大写），而枚举 `AdjudicationBackendKind.MCP == "mcp"`，runbook 与文档示例均为小写（`BACKEND=so`）。`_coerce` 对未知值回落默认 `MCP`，大写值虽仍能跑，但与枚举语义不符。
- **现象**：前端照注释实现会「缺失按 normal」，把未标风险的高危 skill 显示成普通；运维照抄大写 backend 值，一旦后端收紧为严格枚举校验就会被拒。
- **影响**：纯注释/示例层误导，当前运行期无功能影响（`risk_level` 必填路径总会给值；backend 大写值回落 `MCP` 恰好同义）。
- **建议**：`skills.ts:27` 注释改为「缺失/非法按 high 展示（fail-safe）」；`.env.example` 改小写 `mcp`，与枚举及 runbook 示例对齐。

### F19（低-中·合规可观测性）宽松档启动快照未实现：启动期只 `validate`，不记录 effective 档位

- **位置**：`apps/agent-runtime/src/muad_agent_runtime/main.py:869` 与 `apps/agent-worker/src/muad_agent_worker/main.py:92` 均只 `AdjudicationConfigResolver.resolve()` 做校验并丢弃返回值；`resolver.py:18-29` 内部也只有 `parse`/`from_env` + `validate`，无日志/指标。
- **设计要求**：`design §3.4.5`（`backend.design.md:321`）「宽松档启动快照：启动时以结构化日志 + 告警指标记录 effective 档位（env 变更=重启，作为『变更审计』的等价物，RULE-D9）」；RULE-D9 亦要求宽松档生效须落审计并打告警指标。
- **现象**：启动日志与指标里看不到当前进程生效的 `MODE`/域档位；运维无法从日志确认「这个实例其实是 OBSERVE（只记录不拦）」，env 改宽档也没有留痕。运行期放行有 `execute_unreviewed` 指标与审计 JSONB 兜底，可间接看出，但缺启动期主动快照这一层。
- **影响**：宽松档启用属「静默变更」，与 RULE-D9/NFR-SEC-01「宽松档变更可审计 + 告警」的要求存在差距；排查「为什么没拦」时只能看运行期指标反推。
- **建议**：两处启动点 `resolve()` 后打一条结构化日志（`adjudication_mode`/`mode_*`/`on_unavailable`/`source=env|frozen`），并对宽松档（OBSERVE/OFF/FAIL_OPEN）发一次启动指标或专用告警指标；补启动期用例断言日志/指标字段。

### F20（信息）其他观察

- `execute(target=skill)` 缺 `skill_key` 时按 high 处理并粘性抬升（fail-safe，但可能造成过度送审）；
- approved replay 直接放行，不计入 `adjudication_decisions_total`（`policy.py` 审批分支），指标只覆盖当次裁决；
- `SkillCommandAdjudicator.__call__` 与 `evaluate_skill_command` 重复解析域/配置（两次 resolver 调用），可合并；
- `resolve_service.py:180` 把 DB 值直接 `cast` 成 `Literal["high","normal"]`，数据库无 CHECK；非法值会在构造 `ResolvedSkill` 时抛错（pydantic），而 `_risk_level_of` 是 fail-safe high——两处口径不一，建议统一或加 CHECK；
- `_adjudicate_request` 里的 HIGH_RISK_ONLY 过滤（`policy.py:353`）在主路径不可达（前置 `_skip_not_high_risk` 已返回），属防御性冗余；
- `resolver.resolve({})` 走 `from_env`（部署默认）而 `parse({})` 走 ENFORCE，空段语义不一致；`frozen_payload` 写 `schema_version` 但 `parse` 不读（预留，无版本迁移）；
- 旧 `enabled` 快照只存在于本分支开发期——`github/main` 上并没有 adjudication 模块（`git grep adjudication github/main` 为空），生产不存在旧快照兼容包袱；
- Console 对 `effective_risk` **零引用**（`grep -rn effective_risk apps/console-platform` 无输出）：Run 观测不显示 Run 级风险，排查「为什么这条 Run 一直送审」只能查库；PRD/design 未强制，属可观测性缺口；
- Console 审计时间线（`audit_query_repository.py` 的 `tool_call_audit` UNION 列表）**未选出 `risk_level`**，裁决档位只能在库/日志里看；
- `import_skill`（`skill_service.py:503+`）未限制 ADMIN，但导入 `risk_level` 缺省即 `normal`（PRD Q4），不构成特权提升，判为设计一致、不计缺陷；
- 审核段冻结走 `AdjudicationConfigResolver.resolve()`（env，`run_service.py:911`），未接 compaction 那套 `platform_overrides`——这是 PRD Q1 的明确决定（「本期 env，多租户后置，打 Spec Delta」），**不是缺陷**，复核时容易误报；
- `load_skill`/`read_skill_resource` 抬升后，该次只读调用仍以 `decision.risk`（通常 `normal`）进 `AdjudicationPolicy`（`executor.py:3308-3315`），而 Run 已 high；因只读调用不送审、不记指标，当前无实际影响，属语义/未来演进隐患（若此类调用变成送审路径会错标）；
- 导入 `risk_level` 与改标口径不一致但**不构成权限提升**：`import_skill` 的 `_validated_risk_level`（`skill_service.py:568-576`）只校验取值、无角色门，而 `update_skill:308-314` 改标仅 ADMIN；然而导入是**新建**（key 必须不存在）、PRD Q4 本就允许导入时显式选 high/normal，且 BUILDER 不传时默认也是 `normal`，显式传 `normal` 没有增量能力（无法降级已有高危 skill）。若要口径统一，可对「导入时显式传 `risk_level`」补 ADMIN 门，但非安全必需；
- 迁移「非自幂等」（`0072` 的 `add_column` 无 `IF NOT EXISTS`）与 `downgrade` 删列丢数据，属 Alembic 标准语义（版本表保证只跑一次；回滚即放弃该功能），非缺陷；
- 全局 `MODE=OFF` 压过 `forced_high`（`policy.py:177-182`）会把 Run high/高危 skill 也记成 `execute_unreviewed` 放行——这是设计 RULE-D1 ①「全局总闸全放行（含高危）」的既定语义，非缺陷；但一线复核（包括本轮多路走读）会反复把它当漏洞，建议在设计/注释里显式写「高危仍放行、需靠 `high+execute_unreviewed` 告警兜底」，减少误判；
- `skill_command_adjudication.py:262` 注释「Run high 或高危 skill 不可被 OFF 跳过」中的「OFF」指**域档位** OFF（对应 F11 的 `MODE_TASK=OFF`），与全局 `MODE=OFF` 总闸语义不同；含义正确但措辞易被读成「任何 OFF」，可改为「域 OFF」。

---

## 4. 已确认正确的关键点

1. 全局 OFF 总闸、Run high 强制送审（**域** OFF 跳不过）、OBSERVE 只记录：`policy._mode`。注意：全局 `MODE=OFF` 会压过 `forced_high`，这是设计 RULE-D1 的总闸语义（代码注释亦如此），不是缺陷。
2. `HIGH_RISK_ONLY` 仅 skill 域合法（`settings.validate`），未知档位回落 ENFORCE。
3. fail-safe：`normalize_risk` 未知/缺失→high；`SnapshotSkill.risk_level` 缺省 high；Console 读取缺失→high。
4. 风险「只升不降」：SQL 用 high 优先 CASE（未用 `GREATEST`），续跑继承同会话最近非空值。
5. 先升再审：runtime 抬升后才计算 `forced`；worker `_run_skill` 先抬升再送审。
6. skill 上下文抬升：runtime 与 worker 均覆盖 execute/load_skill/read_skill_resource，缺失风险→high。
7. 指标替换：旧 `adjudication_unreviewed_total` 无残留；`skip_reason` 区分 off/observe/过滤/fail_open。
8. 送审文本与执行 argv 同源；SO 后端超时/错误 → unavailable（进 settle，不吞异常）。
9. 审计 JSONB 合并在 HEAD 用两段列名 + `NULLIF` 折平 null，符合 PostgreSQL 语法（已编译验证）。
10. Console：400 校验、ADMIN 改标、审计前后值、导入缺省 normal；i18n 中英齐全。
11. 迁移：单头 0072，回填与 downgrade 对称，索引合理。
12. 启动期与执行期都会 `validate()`：非法域档位在启动/首个 Run 前即失败，不会带病运行（`main.py` 两服务 + `executor.py:3348`）；缺的是把生效档位记录下来（见 F19）。

---

## 5. 测试覆盖观察

- 新增测试基本是**行为断言**而非源码字符串：`test_task_scope_risk_raise.py`（load_skill 抬升）、`test_degrade_matrix.py`（只读不计指标、fail_open 标签）、`test_skill_risk_api.py`（400/403/读取 high）、`test_task_preflight.py`（command_field 扫描）、`test_settings_domain_mode.py`（三入口默认）、`test_skill_risk_ui_contract.py`（前端 fail-safe high）。
- 少量用例是源码断言（`test_runtime_config_wiring.py` 用 `inspect.getsource` 检查 `validate()`/无 `from_env`），比较脆，但能守住回归。
- 缺口：非命令型外部工具（F1）、heuristic 审计（F10）、`MODE_TASK=OFF`×`MODE_SKILL` 交叉（F11）、AGENTIC 抬升跨续跑持久化（F12）、fail-open 观测（F13）、非法 `MODE` 回落（F15）、无人值守拒绝指标（F16）、大小写归一（F17）没有用例；续跑继承排序（F4）无 DB 用例；宽松档启动快照日志/指标（F19）无用例；replay 指标口径（F20）无用例；F18 为注释/示例漂移，无测试必要。
- 另缺口（runtime 侧交叉核对补充）：「执行期 `validate()` 抛错」无专测；「抬升 SQL 缺 tenant 过滤」（F2）无专测；审计 upsert 并发竞争、继承查询 `start_time` 为 NULL 时的选择无对应用例。
- E2E fixture `e2e/support/list-layout-fixtures.ts:13-18` 的 `SkillListItem` 未带 `risk_level`（TS 类型该字段可选），风险徽标的展示语义未在 E2E 覆盖，仅单元/契约测试保护。
- 本机执行：435 passed / 8 skipped；DB 相关用例（迁移、审计、Console API、worker 端到端）本地 skip，需 CI/acceptance。

---

## 6. 走读限制

- 未在真实 PostgreSQL 上执行迁移/审计写/Console API；相关结论为静态推演 + SQL 编译验证。`audit_batcher.py` 的 `nullif(excluded.x, NULL::jsonb)` 折平 JSONB null 只在编译层确认了 SQL 合法（`test_audit_upsert_sql`），「绑定参数渲染为 `'null'` 时折平行为是否符合预期」仍需实库/CI 验证。
- 前端只做了代码与契约核对，未在浏览器验证交互。
- 走读基于 HEAD `80607d28`；后续提交可能改变结论。

---

## 7. 修复复核（2026-12-22，工作区未提交改动）

复核口径：当前 HEAD 仍是 `80607d28`，修复全部在工作区未提交改动（26 个 M + 2 个新文件 `effective_risk.py`/`startup.py`）；本节结论基于 `git diff` 与原地代码，不改代码。

### 7.1 已修复并验证

| 项 | 修复 | 证据 | 验证 |
| --- | --- | --- | --- |
| F2 | 抬升/读取 SQL 收敛为共享常量 `RAISE_EFFECTIVE_RISK_SQL`/`READ_EFFECTIVE_RISK_SQL`，均带 `tenant_id` | `adjudication/effective_risk.py`；runtime `run_effective_risk.py` 取 `ExecutorRunContext.tenant_id`（`executor.py:297`）；worker 取 `frozen.tenant_id` | `test_run_effective_risk` 断言 tenant 绑定 |
| F4 | 继承查询 `ORDER BY start_time DESC NULLS LAST, id DESC` | `run_effective_risk.py` | 定向测试通过（索引未补，属优化建议） |
| F9 | runtime 与 worker 统一「`skill_key` 非 None 即进入 skill 上下文」+ `str()` 查表 | `executor.py:3239-3254`、`tools.py:484-494` | 定向测试通过 |
| F10 | `heuristic` 写入 `AdjudicationDiagnostic` → 审计 JSONB | `policy.py:361-379,413,495` | 有审计断言用例 |
| F11 | 不改行为，改为**文档+注释+测试**固化「`MODE_TASK=OFF` 是任务通道总开关（SKILL/BATCH 一并放行）」 | runbook「注意：`MODE_TASK=OFF` 是任务通道总开关…」；`skill_command_adjudication.py:262` 注释；`test_skill_command_adjudicator_wiring.py:67`、`test_skill_command_risk_routing.py:101` | 测试守护 |
| F12 | AGENTIC 父 Run 抬升**落库 + 续跑读回**；落库/读回失败降级为内存前向窗口 + WARNING | `agentic/run.py:348-380`（`_effective_risk_bridge`）、`tools.py:506-508`（`persist_effective_risk`） | `test_task_scope_risk_raise.py::test_persist_failure_degrades_to_in_memory_raise`（见 7.4/7.5） |
| F13 | fail-open 分支改为复用 `unreviewed_unavailable()` 走 `_apply(EXECUTE_UNREVIEWED)`，审计 + 指标同口径 | `tools.py:505-520`、`policy.py` `unreviewed_unavailable`、`skill_command_adjudication.py` fail-open 分支 | `test_backend_unavailable_fail_open_records_audit_and_metric`（见 7.4/7.5） |
| F14 | 三个错误码补中英文案 | `config/api-messages.yaml`、`delivery/messages.py` | `test_delivery_messages.py`（含审核错误码专用文案用例） |
| F15 | 非法 `MODE` → **ENFORCE + WARNING**（不再静默回 OBSERVE） | `settings.py:201-210` | 有非法值/空串用例 |
| F16 | unattended 的 review→deny 记 `block`（与 `_intent_unknown_decision` 同口径） | `policy.py:453-459` | `test_unattended_deny.py` |
| F17 | `normalize_risk` 做 `strip().lower()` 归一 | `domain_resolver.py:31-33` | 有大小写用例 |
| F18 | `skills.ts` 注释改「缺失/非法按 high」；`.env.example` backend 改小写 `mcp` | 两文件 diff | 文本核对 |
| F19 | 新增 `startup.py::emit_startup_snapshot`：结构化日志 + 宽松档启动指标，runtime/worker 启动各调一次 | `main.py:871`、`worker/main.py:94`、`test_startup_snapshot.py` | 有测试 |
| F3/F5/F6/F7 | PRD Q2 措辞、runbook 档位键口径+非法值说明、`run_service` 注释、0071 注释修正 | 文档/注释 diff | 文本核对 |
| F8 | 保留 HIGH_RISK_ONLY 过滤并注明「防御未校验 settings」+ 测试引用；argv 提取口径未变 | `task_command_preflight.py:64-67` | `test_task_preflight_risk` |

### 7.2 遗留（未修复）

> 下列三项已在 §7.4 整改完成（2026-12-22）。

- **F1 仍存在，且新增的规避指引不成立**（中）：runbook 写「在工具契约 `command_field` 上声明关键参数字段，交由 `skill_command.command_text_for` 读取」；但 `command_text_for`（`skill_command.py:120-140`）的非 skill 分支只读 `arguments["command"]`、**完全忽略 `command_field`**；`PreparedToolCall.command_field` 也只对 skill 由 `_skill_command_field` 填充（runtime `executor.py:3303-3305`），`ToolDefinition.command_field`（`tools/pipeline.py:102`）无人读取。照文档声明仍不会生效。建议二选一：实现（prepare 读 `ToolDefinition.command_field` + `command_text_for` 非 skill 分支使用它），或把该句改成「当前不支持，需改代码」。
- **F12 缺失败降级与测试**（低-中）：`_effective_risk_bridge._read()` 与 `_persist` 直接抛（`raise_run_effective_risk` 在 Run 不存在时抛 `LookupError`），AGENTIC 热路径新增 DB 依赖；DB 抖动或 Run 被删会中断工具调用，而不是降级为内存前向窗口（原建议即「落库失败降级内存 + warning」）。无回归测试。
- **F13 只补了指标、未落审计**（低）：fail-open 分支绕过 policy 直接返回 `base(call)`，`tool_call_audit` 无该次放行记录；原建议为「审计 + 指标」。与 `policy._apply` 的 `EXECUTE_UNREVIEWED`（带 `audit=`）不完全同口径。

### 7.3 本轮执行结果

- `tests/agent_core/adjudication`：**444 passed / 8 skipped**（较原基线 435 增加 9 个新用例）。
- runtime 定向（`test_run_effective_risk`、`test_adjudication_policy_domain`、`test_skill_risk_snapshot`、`test_audit_upsert_sql`、`test_adjudication_high_risk_fail_closed`）：**26 passed**。
- `tests/agent_core` 全量：1052 passed / 61 failed / 10 skipped；61 个失败全部集中在 `test_sandbox_runner`/`test_sandboxed_skill_executor`/`test_skill_output_path` 等 bwrap 符号链接用例，为 Windows 无 Linux 沙箱的既有环境性失败，与本次审核改动无关。
- F12/F13 的修复无测试用例（diff 中未见对应测试文件）；F1 的 runbook 指引若不可实现，属文档缺陷。

### 7.4 第二轮整改（2026-12-22，处理 §7.2 三项）

- **F1 文档（已修）**：runbook「已知限制（F1）」改为如实描述——`command_text_for` 非 skill 分支只读 `arguments["command"]`、忽略 `command_field`；`PreparedToolCall.command_field` 仅 skill 由 `_skill_command_field` 填充；`ToolDefinition.command_field` 未被任何代码消费。明确标注「当前实现不支持该覆盖，需先接通链路」，删除原不成立的规避办法。
- **F12 失败降级（已修）**：
  - `_TaskScopeAdjudicationPolicy.__call__` 的 `persist_effective_risk` 用 `try/except` 包裹，失败降级为 `_raise_local_risk` 内存前向窗口 + `WARNING`（`agentic/tools.py`），不中断工具调用；
  - `_effective_risk_bridge._read()` 失败降级为 `None`（退回快照继承值）+ `WARNING`（`agentic/run.py`）；
  - 回归测试：`test_task_scope_risk_raise.py::test_persist_failure_degrades_to_in_memory_raise`。
- **F13 审计（已修）**：agentic fail-open 分支改为「先过 allowlist，再复用 `AdjudicationPolicy.unreviewed_unavailable()`」，走 `_apply(EXECUTE_UNREVIEWED)` 统一组装 → `tool_call_audit` 落 `diagnostic_json.adjudication`（verdict=unavailable）+ 指标 `execute_unreviewed/backend_fail_open`；删除原先「仅记指标、直接 `base(call)`」的绕过路径（`agentic/tools.py`、`policy.py`）。
  - 回归测试：`test_task_scope_risk_raise.py::test_backend_unavailable_fail_open_records_audit_and_metric`。

**验收**：`tests/agent_core/adjudication` **446 passed / 8 skipped**（较 §7.3 的 444 再 +2）；runtime 定向仍全绿；改动文件 `ruff check` 全部通过；runtime/worker 相关模块导入冒烟通过。

### 7.5 第二轮整改复核（2026-12-22，独立验证）

三项均已核实为**真实修复**，非仅文档声明：

- **F1（文档）**：runbook「已知限制（F1）」（`docs/operations/adjudication-backend-integration.md:74`）已删除原无效规避办法，改为如实写明「`command_text_for` 非 skill 分支只读 `arguments["command"]`、忽略 `command_field`；`PreparedToolCall.command_field` 仅 skill 填充；`ToolDefinition.command_field` 无人消费；当前不支持，需先接通链路」。与代码一致（`skill_command.py:120-140`、`executor.py:3303-3305`、`tools/pipeline.py:102`）。另 `:201` 的「契约声明 `command_field` 时预扫也会扫该字段」属实——预扫 `_command_field_of`/`_scan_section`（`task_command_preflight.py:99-121`）确实读并扫该字段，与运行期口径不同但只用于提前失败，不影响放行。
- **F12（降级）**：`tools.py` 的 `persist_effective_risk` 已 `try/except` → `_raise_local_risk` 内存抬升 + `WARNING`；`agentic/run.py::_effective_risk_bridge._read` 已 `try/except` → `None`（退回 `_frozen_effective_risk` 快照值，`tools.py:611-616`）+ `WARNING`。测试 `test_persist_failure_degrades_to_in_memory_raise` 真实断言「persist 抛错后不中断且 `effective_risk=="high"`」。
- **F13（审计）**：新增 `AdjudicationPolicy.unreviewed_unavailable()`（`policy.py:475-495`），构造 `verdict("unavailable")` 后走 `_apply(EXECUTE_UNREVIEWED)` 统一组装；`tools.py:528` 在 allowlist 通过后调用它，`_apply` 落 `audit` 且指标记 `execute_unreviewed/backend_fail_open`（`policy.py:435-440`）。测试 `test_backend_unavailable_fail_open_records_audit_and_metric` 真实断言 `audit["diagnostic_json"]["adjudication"]["decision"]=="unavailable"` 与指标标签。

**独立复跑**：`tests/agent_core/adjudication` 446 passed / 8 skipped；加 runtime 五个定向文件合计 **472 passed / 8 skipped**，与开发者报告一致。

**仅剩轻微观察（不阻塞）**：① `_read` 的降级路径无单测（`persist` 有；`_read` 需构造会抛错的 `session_factory`，成本略高）；② `backend_unavailable` 且域档位为 OBSERVE 时，`_apply` 先判 mode 使 `skip_reason="mode_observe"` 而非 `backend_fail_open`（优先级合理，仅影响指标细分，不影响放行/审计）；③ worker 依赖真实库的集成用例仍需 `make acceptance` 复跑。至此 §7.2 三项全部关闭，无遗留阻塞项。
