# 高危 skill 域档位审核 — 分支代码走读报告

**走读对象**：`feat/high-risk-skill-scoped-adjudication`（HEAD `7ca2d1ff`）
**对比基线**：GitHub `main` = `092606a1`（`github/main`，其 tip 为本分支的 merge-base）
**走读起点**：`7179fbe`（command-inspector 需求收尾提交）之后
**产出日期**：2026-12-21
**配套文档**：`.prd.md`（PRD）、`.backend.design.md`（设计）、`.scenarios.md`（人工场景）、`.md`（11 个 TASK）、`.issues.md`（问题流水）

---

## 0. 走读范围校准（先纠正一个容易误读的数字）

`7179fbe..HEAD` 共 **182 个提交**，但其中 **138 个是 mainline 提交**（`7179fbe..github/main`，随 `github/main` 合入本分支，已在上游审过），真正属于本分支、且在 `7179fbe` 之后的新工作是 **44 个提交**（43 个普通提交 + 1 个合并提交 `e7bdee85`）：

```
git log --oneline 7179fbe..HEAD --not github/main   →  44 commits
```

另一条口径：`github/main..HEAD` = 130 个提交 = 86 个 command-inspector 旧工作 + 44 个本需求工作。command-inspector 已在 `.code-flow/tasks/archived/2026-11-25/` 有独立走读，本报告不重复。

**本报告实际走读面**（44 个提交）：唯一文件 64 个生产文件、22 个新增测试文件、2 个迁移（`0071_adjudication_consolidated` 合并审核/无人值守 DDL、`0072_skill_risk_and_run_effective_risk`）、2 份 docs、5 份 `.code-flow` 文档；按提交累计 +7559/−932。

> 说明：走读以 **HEAD 的最终代码**为准。历史上若干中间提交被后续修复覆盖（例如审计 JSONB 合并先引入 `_merge_review_diagnostic`、后被 `preserve_json_keys` 替换），本报告只对 HEAD 事实下结论。

---

## 修复状态（二次复核 2026-12-21，提交 `147288cb`）

本报告 23 条逐条复核后的状态：

- **✅ 已修复（18 条）**：F2–F7、F9、F10、F12、F14–F20、F22、F23。
- **❌ 未修复（1 条）**：**F13** —— 提交声称已修，但复核与实跑证明抬升为空操作（见 F13 与 §10.1），需开发者重做。
- **⚠️ 部分修复（1 条）**：**F1** —— 启动装配与冻结点已补 `validate()`；执行期使用冻结设置（`executor.py` 的 `request.adjudication or resolve()`、`run_service.adjudication_settings_of`）仍未校验。
- **⚠️ 代码已修、前端待对齐（1 条）**：**F8** —— 后端读取改为 fail-safe high，设计与任务文档已同步；前端 `normalizeSkillRisk` 缺省仍为 `normal`（F26）。
- **➖ 暂不处理（2 条）**：F11 可接受、F21 建议性。

二次复核新发现 F24–F28 见 §10；其中 F25/F26/F27 已在本次文档更新中修正，F24/F28 留给开发者。

---

## 1. 结论摘要

- **代码未发现阻塞级缺陷**。PRD/设计中的核心不变量（优先级链、只升不降、fail-safe 默认、指标替换、沙箱门禁）在 HEAD 代码中均成立，并已用单测/编译验证（见 §6）。
- **1 项高危属文档/运维**（F15：runbook 迁移基线整段过期，照做会 stamp 到不存在的 revision）；**中等 6 项、低/信息 16 项**需要决策或文档对齐，集中在：启动期配置校验缺失、两套默认姿态、`from_env` 残留、worker 与 runtime 的风险抬升不对称、Console 改标权限前后端不一致、任务域 kill-switch 的交叉语义、指标口径噪声。
- 11 个 TASK 全部 `done`；任务文档声明的 84 个 Paths/Tests 路径 **84/84 存在**。
- 本机可跑的 66 个审核内核单测 **全部通过**；依赖 PostgreSQL 的迁移/审计写/Console API 测试本机无法执行，归属 CI/acceptance（见 §6.3）。

---

## 2. 需求实现全景（TASK → 代码落点）

| TASK | 主题 | 主要落点 | 走读结论 |
|---|---|---|---|
| 001 | 解析器单一来源、删 `enabled`、快照冻结 v2 | `adjudication/settings.py`、`resolver.py`、`policy.py`、`run_service.py` | 基本达成；启动期 `validate()` 与 `from_env` 残留见 F1/F3 |
| 002 | `settle(mode,outcome,risk)` 纯函数、OnUnavailable 三态、域档位收敛 | `settings.py:settle`、`policy._apply` | 成立（§3.3） |
| 003 | 迁移 `skill.risk_level` | `migrations/versions/0072_...py` | 成立；编号漂移见 F9，缺 CHECK 见 F8 |
| 004 | 判定核心：域/风险/意图未知/优先级 | `domain_resolver.py`、`policy._mode/_triggered/_apply` | 成立（§3.1/§3.2）；`MODE_EGRESS` 无消费方见 F9 |
| 005 | 快照 `skill_catalog_json`/`policy.adjudication` 冻结与兼容 | `run_service.py:479-560,630-645`、`contracts/snapshot.py` | 成立；`parse` 与 `frozen_payload` 键一致 |
| 006 | Run `effective_risk` 抬升与续跑继承 | `run_effective_risk.py`、`executor.py:3290-3320` | 成立（§3.2）；worker 侧见 F4/F13 |
| 007 | worker 通道接线（任务/命令送审） | `agentic/tools.py:445-575`、`skill_command_adjudication.py`、`schedule_admission.py` | 成立；kill-switch 交叉语义见 F5 |
| 008 | 高危强制隔离 + 任务创建预扫 | `worker/executor.py:450-478`、`task_command_preflight.py` | 成立（§3.6） |
| 009 | Console 风险标记 400 + 审计 | `console .../skill_service.py` | 成立（§3.7） |
| 010 | Console 前端 UI/i18n/契约 | `modules/skill-management/*`、`RunEventDetails.tsx` | 路径已校正，实现与契约一致（前端细节以 `.issues.md` 为准） |
| 011 | 文档/runbook 收尾 | `docs/operations/adjudication-backend-integration.md` | 存在事实漂移，见 §5 |

---

## 3. 核心机制走读（正确性）

### 3.1 优先级链（RULE-D1 / PRD §4.3）

`policy.py:175` 的 `_mode()` 实现顺序与 PRD 一致：

1. **全局 `MODE=OFF` 总闸** → 直接 `OFF`，任何 Run 高风险都不能绕过（`policy.py:177-179`）；
2. 否则取域档位 `settings.effective_mode(domain)`（显式域档位优先，缺省继承全局）；
3. `forced_high`（本次调用判定为 high，或 Run `effective_risk=high`）且档位**不是 OBSERVE** 时升为 `ENFORCE`（`policy.py:181-183`）——因此「域 OFF 跳不过高危」「Run high 强制送审」成立，同时 OBSERVE 仍只记录不拦（与 S-09 一致）。

`HIGH_RISK_ONLY` 仅 skill 域合法：`validate()`（`settings.py:128-134`）逐域校验，`_coerce_domain_mode` 对未知串回落 ENFORCE（`settings.py:229-236`）。

**结论：成立。** 唯一需要文档补一句的是 PRD §4.3 优先级表第 2 行「按 ENFORCE 拦」未注明「域 OBSERVE 例外」（F10）。

### 3.2 风险模型（skill 风险 / 意图未知 / Run 粘性）

- `RiskDomainResolver.resolve`（`domain_resolver.py:23-59`）：`execute(target=skill)` → `skill` 域并取 `skill.risk_level`；否则 `effective_risk` 粘性优先；再否则按通道（task/chat）。`normalize_risk` 对**未知值一律判 high**（fail-safe）。
- 快照里的缺省同样是 high：`contracts/snapshot.py` 的 `SnapshotSkill.risk_level` 缺省 `"high"`，`resolve.py`/`scheduling.py` 同口径，旧快照不会因为缺字段而降级为 normal。
- Run 抬升（runtime）：`run_effective_risk.py:36-39` 使用
  `SET effective_risk = CASE WHEN effective_risk='high' OR :risk='high' THEN 'high' ELSE 'normal' END`，**刻意不用 `GREATEST`**（text 按字典序 `'normal'>'high'` 会永远升不上去），并带 `tenant_id` 过滤；续跑继承 `run_effective_risk.py:47-60` 按 `start_time DESC, id DESC` 取同会话最近一条非空记录。
- 先升再审：runtime `executor.py:3300-3312` 在做审核前先抬升（`_raise` 用独立 session 提交），随后 `forced = self.effective_risk == "high"`，保证高危 skill 那一次 `execute` 本身就在 ENFORCE 下送审。

**结论：成立。** 但 worker 侧只对 `execute(target=skill)` 抬升，未覆盖 `load_skill`/`read_skill_resource`（F13）。

### 3.3 `settle` 矩阵与 OnUnavailable

`settings.py:239-274`：`OFF` 放行；`OBSERVE` 只记录不拦（含高危）；`ENFORCE`/`HIGH_RISK_ONLY` 按 FAIL_CLOSED/REQUIRE_HUMAN/FAIL_OPEN 三态收敛，`REQUIRE_HUMAN` 在无人值守下判 `REVIEW`、在交互态给 `ReviewSignal`。`risk` 形参在 `settle` 内 `del` 掉（文档已注明「风险过滤在上层做」），签名与任务文档 `settle(mode,outcome,risk)` 一致（实现多了 `on_unavailable` 关键字，属预期）。

`_apply`（`policy.py:413`）把 `EXECUTE_UNREVIEWED + heuristic review` 在 ENFORCE 下升级为 `REVIEW`，实现了 S-12 的「ENFORCE 下 normal 也跑 heuristics 并可拦截」。

**结论：成立。**

### 3.4 指标与观测

- 旧指标 `adjudication_unreviewed_total` 已从代码与文档中移除，无残留（全仓 grep 命中 0）；新指标 `adjudication_decisions_total{decision,skip_reason,risk}` 定义于 `adjudication/metrics.py`，`skip_reason` 取值含 `mode_off`/`mode_observe`/`not_high_risk_skill`/`intent_unknown`/`""`。
- `heuristic_hit` 只进审计/日志、不进指标，符合设计。
- worker 已安装指标 recorder（`worker/service.py`），修复了「worker 指标从未上报」。

**结论：成立**，但 HIGH_RISK_ONLY 档位下的指标口径存在稀释（F6）。

### 3.5 快照冻结与兼容

`frozen_payload()`（`settings.py:113-126`）写入 `schema_version + adjudication_mode + mode_skill/chat/task/egress + on_unavailable + backend/so_*`，**不含旧 `enabled`**；`parse()`（`settings.py:137-162`）读取同名键，往返一致。旧快照缺域档位 → `None` → 继承全局；段内未知档位 → `ENFORCE`。

**结论：成立。** 但 H-1：`parse({})`/裸构造与 `from_env()` 的默认姿态不同（F2），且模块 docstring 已与实现不符。

### 3.6 worker 通道（预扫 + 送审 + 隔离）

- 任务创建预扫 `task_command_preflight.py`：`OFF`/`OBSERVE` 放行建单，`ENFORCE` 下按共享 heuristics 命中即拒；`AGENTIC` 建单时 skill 未定按 `normal` 兜底（运行期再权威判定）。S-12/S-15 的行为与此一致。
- 任务内命令送审 `agentic/tools.py:445-505`：先按域/风险判定，`execute(target=skill)` 时本地只升不降；`backend_unavailable` 且非 high → 直接走 base（不审），high → 按 `on_unavailable` 处置（默认 fail-closed），与 dc20f5e0 的「未配置审核官普通 skill 放行、高危 fail-closed」一致。
- 高危强制隔离 `worker/executor.py:407-414`（判定）与 `:466`（调用）：顺序为 先抬升（`:430-448`）→ 送审（`:453-465`）→ `_require_isolation_for_high_risk` 要求 `sandbox_mode == "bwrap"`，否则以 `SANDBOX_UNAVAILABLE` 拒绝执行；这条门禁独立于审核档位，`MODE_TASK=OFF` 也关不掉。

**结论：成立**（隔离只校验配置档位，bwrap 二进制实际缺失时在启动阶段失败，属 fail-closed，可接受）。

### 3.7 Console

- 风险标记写入：`skill_service.py:_validated_risk_level` 只接受 `high/normal`，非法值抛 `AppError(COMMON_BAD_REQUEST)` → 400（而非 Form pattern 的 422）；导入路径同函数、缺省 `normal`。
- 审计：改标走既有 `UPDATE` 审计，`before` 快照已含 `risk_level`，可回溯前后值。
- 读取：`_risk_level_of` 把缺失/非法映射为 `normal`，与设计「读取默认 normal、运行期 fail-safe high」一致。
- 前端服务路径已在 TASK-010 校正为 `modules/skill-management/services/skills.ts`。

**结论：成立**；展示与执行的非法值不对称见 F8，OpenAPI 枚举丢失见 F11。

### 3.8 迁移

迁移链为 `0067 → 0068 → 0069 → 0070 → 0071 → 0072`，单头 `0072`，无重号断链（`test_skill_risk_migration.py` 校验单头）。

- `0071_adjudication_consolidated.py`：合并稿，补齐 `mcp_server.capabilities`（JSONB NOT NULL DEFAULT `'[]'`，存量回填）、`tool_call_audit` 的 `adjudication_decision/source/adjudicator_ref` 三列（nullable String）+ 索引 `(tenant_id, adjudication_decision)`、`run_record.unattended`（bool NOT NULL DEFAULT false）。
- `0072_skill_risk_and_run_effective_risk.py`：`skill.risk_level`（`String(16) NOT NULL server_default='normal'`，存量 normal）、`run_record.effective_risk`（可空）、`tool_call_audit.risk_level`（可空），与设计 §3.3 表一致；两迁移的 `downgrade` 均为对称删列，集成测试覆盖「升级→回填→downgrade→再升级」往返。

**结论：成立**；DB 层无 `CHECK(high|normal)`（F8）、无 `IF NOT EXISTS`（alembic 一次性执行，可接受）；`0071` 文件头注释仍写「接在 0067 之后」，与下一行 `down_revision="0070"` 表述相左（F22）。

### 3.9 审计 JSONB 合并（历史坑复核）

HEAD 的实现已不是 `_merge_review_diagnostic`（该函数已删除），改为 `AuditEntry.preserve_json_keys` + `audit_batcher._update_assignment` 里的**两段列名** `literal_column(f"{table}.{column}")`，并在合并前 `NULLIF(new_value, 'null'::jsonb)` 折平 JSONB 标量 null。我用 SQLAlchemy 编译了这条 `INSERT ... ON CONFLICT DO UPDATE`，生成的 SET 子句只引用 `tool_call_audit.<col>`（合法两段名），VALUES 为普通参数——**此前担心的「三段名/missing FROM-clause」与「[null, {...}] 数组」两个坑均已消除**。

---

## 4. 问题清单

> 编号仅在本报告内使用。已在 `.issues.md` 记录并修复的历史问题不重复列出；下列均为 HEAD 代码中新观察到的待决项。

### F1（中）启动期配置校验未实现 — ✅ 已修复，待复核（执行期补 `settings.validate()`）

- **位置**：`packages/agent-core/src/muad_agent_core/adjudication/resolver.py:28`（全仓 `.validate()` 唯一调用点）；设计 `.backend.design.md` §3.7.7 要求「runtime / worker / console 启动装配时调用 `settings.validate()`」。
- **现象**：启动入口（`main.py`/bootstrap/CLI）均未调用校验；非法域档位（如 `MUAD_ADJUDICATION_MODE_CHAT=HIGH_RISK_ONLY`）不会在启动时失败，而是在第一次 `resolve()` 时抛 `AdjudicationConfigError`——可能落在任务建单接口（500）或 Run 执行期。
- **影响**：配置错误暴露点后移、定位成本高；错配期间表现为「建单/执行随机失败」。更糟的是两侧不一致：runtime 走 `parse`（`run_service.py:643`）**不校验**，非法 `mode_chat=HIGH_RISK_ONLY` 会被静默接受，使 normal 聊天命令按 `HIGH_RISK_ONLY` 被跳过（fail-open），而 worker 走 resolver 会抛错——同一份冻结快照两边行为不同。
- **建议**：在 worker/runtime/console 启动装配处显式 `AdjudicationConfigResolver.resolve()` 并 `validate()`，启动即失败；或在 `resolve()` 外层统一捕获并记为启动错误。

> **二次复核（2026-12-21）**：⚠️ 部分修复。`main.py` 已补启动期 `resolve()`+`validate()`，冻结点 `run_service.py` 也改走 resolver。但执行期 `executor.py` 的 `settings = request.adjudication or AdjudicationConfigResolver.resolve()` 对**冻结设置**不校验，`run_service.adjudication_settings_of`（`parse`）同样不校验——旧快照/坏配置仍可能在 runtime 静默放行、在 worker 抛错。建议在构造 `_RunScopeAdjudicationPolicy` 时对冻结段补一次 `validate()`。

### F2（中）两套默认姿态且 docstring 与实现不符 — ✅ 已修复，待复核

- **位置**：`settings.py:4-5`（模块 docstring 称「`from_env`/`parse` 运行时默认 OBSERVE + skill HIGH_RISK_ONLY」）vs `settings.py:141`（`parse` 实际默认 `ENFORCE`）、`settings.py:81-82,90-92`（裸构造默认 `ENFORCE + FAIL_CLOSED`、域档位 `None`）；`from_env` 为 `OBSERVE + skill HIGH_RISK_ONLY`（`settings.py:183,196-197`）。
- **现象**：同一「未配置」状态，走 `from_env()` 得到观察态（不拦），走 `parse({})`/裸构造得到严格态（拦）。docstring 仍描述旧行为。
- **影响**：阅读者容易误判默认安全姿态；任何新代码只要选错构造路径，行为就相反。对旧快照「整段缺失」会用 ENFORCE 恢复，可能与预期不符。
- **建议**：修正 docstring；在设计里显式写明「部署未配置 → OBSERVE（观察）」与「快照段缺失/非法 → ENFORCE（严格）」两条语义，并加一条回归测试分别锁定。

### F3（中）「单一 resolver」未完全落实，冻结点绕过校验 — ✅ 已修复，待复核

- **位置**：`apps/agent-runtime/.../run_service.py:909`（冻结时 `adjudication=AdjudicationSettings.from_env()`）、`executor.py:3344`（未携带冻结设置时回退 `from_env()`）。
- **现象**：设计 D-1 称「worker/runtime 全部改走 resolver」，实际 runtime 仍有 2 处直接 `from_env()`；冻结路径既不经过 resolver 也不 `validate()`，可能把非法配置冻结进快照，之后每次解析都抛错。
- **影响**：当前行为等价（resolver 无快照时也走 `from_env`），但属隐性耦合；与 F1 叠加会把错配固化。
- **建议**：冻结点改为 `AdjudicationConfigResolver.resolve()`（或 `from_env()` 后显式 `validate()`），并补单测断言冻结段非法配置在建单期即失败。

### F4（低-中）worker 抬升 SQL 未带 tenant 过滤 — ✅ 已修复，待复核

- **位置**：`apps/agent-worker/src/muad_agent_worker/application/skill_command_adjudication.py:112-122`（`UPDATE runtime.run_record ... WHERE id = :run_id`）vs runtime `run_effective_risk.py:36-39`（`WHERE id = :run_id AND tenant_id = :tenant_id`）。
- **现象**：两处同义实现租户约束不一致。
- **影响**：`id` 是全局唯一 UUID，实际不可越权；但缺少防御纵深，且两处 SQL 重复易漂移。
- **建议**：worker 复用 runtime 的 `raise_effective_risk`（下沉到共享包），或至少对齐 tenant 条件。

### F5（低）`MODE_TASK=OFF` 与 `MODE_SKILL` 的交叉语义未定义 — ✅ 已修复，待复核

- **位置**：`skill_command_adjudication.py:257-275`（先按 `task` 域判 OFF 早退），随后 `probe.domain="skill"`，再按 `skill` 域 `effective_mode` 判定。
- **现象**：`MODE_TASK=OFF` 会让**非高危的 SKILL/BATCH 任务命令**直接放行，即使 `MODE_SKILL=ENFORCE`；反向则不会（`MODE_SKILL=OFF` 只是让 skill 域不审，task 域 ENFORCE 仍会审非 skill 命令）。这是继承旧 `TASKS_ENABLED` kill-switch 的结果。
- **影响**：运维以为「只关任务域」时，可能连带关掉 skill 域审核。runbook 已有「任务通道关闭用 `MODE_TASK=OFF`」（`docs/...:25,175`）的说法，但未说明它对通道内 SKILL/BATCH 执行的覆盖关系。
- **建议**：在 PRD/设计写清「`MODE_TASK=OFF` 是任务通道总开关，覆盖通道内所有执行（含 SKILL/BATCH）」；如不希望覆盖，则 OFF 早退应改用 `probe.domain`。

### F6（低）HIGH_RISK_ONLY 下指标口径被稀释 — ✅ 已修复，待复核

- **位置**：`policy.py:233`（`__call__` 里 `_skip_not_high_risk` 先于 `_triggered:237` 执行）与 `policy.py:330`（`evaluate_text` 同），记录点 `policy.py:199,354`。
- **现象**：HIGH_RISK_ONLY 档位下，所有 non-high 调用（包括只读、非外部工具）都会记一条 `decision="allow", skip_reason="not_high_risk_skill"`。
- **影响**：`adjudication_decisions_total` 的 allow 计数失真，难以据此判断「本应审核却被跳过」的比例。
- **建议**：把该跳过口径移到 `_triggered` 之后（仅对「本会送审」的调用记录），或单独用 `skip_reason` 区分「未触发」与「HIGH_RISK_ONLY 过滤」。

### F7（信息）`risk_level` 双重默认值 — ✅ 已修复，待复核

- **位置**：`policy.py:108`（`AdjudicationPolicy.risk_level` 默认 `"high"`）vs `policy.py:420`（`_apply(..., risk_level="normal")`）。
- **现象**：包装层逐调用 `dataclasses.replace(risk_level=decision.risk)` 兜住了，默认值实际不被使用；但两处默认相反，属潜在陷阱。
- **建议**：统一默认（或改为必填），消除「漏传即改变指标语义」的可能。

### F8（低）DB 无枚举约束，读/执行对非法值处理不对称 — ✅ 已修复，待复核（后端读取与前端缺省均 fail-safe high）

- **位置**：`migrations/versions/0072_...py`（`skill.risk_level` 仅 `String(16) NOT NULL DEFAULT 'normal'`，无 CHECK）；`skill_service.py:_risk_level_of`（非法→`normal`）、`resolve_service.py:180`（把原值直接 `cast` 为 `Literal["high","normal"]`）vs `domain_resolver.normalize_risk`（非法→`high`）。
- **现象**：直接 SQL 写入 `High`/`HI` 时，控制台展示 `normal`，`resolve_service` 构造 `ResolvedSkill` 会因 Literal 校验失败而报错，运行期按 `high` 送审——三处口径各不相同。
- **影响**：展示与执行不一致，排障时易误判。
- **建议**：加 `CHECK (risk_level IN ('high','normal'))`，或统一非法值处理口径（建议读取侧也 fail-safe 为 high 并告警）。

### F9（低）`MODE_EGRESS` 无消费方（本期有意） — ✅ 已修复，待复核

- **位置**：`settings.py`（解析/校验/冻结均支持 `mode_egress`），`domain_resolver.py` 无 egress 分支，全仓无 `domain="egress"` 调用点。
- **现象**：`MUAD_ADJUDICATION_MODE_EGRESS` 是「可配置但永不生效」的死键。设计已注明「本期只保留配置位与校验，不接 egress 工具」，但 PRD §4.3 列出四档位时未标注。
- **建议**：PRD 补一句「egress 本期无触发点」；或让配置解析对设置 egress 时打印一次告警，避免运维误以为已生效。

### F10（信息）PRD 优先级表缺 OBSERVE 例外说明 — ✅ 已修复，待复核

- **位置**：`.prd.md` §4.3 表第 2 行「Run high → 按 ENFORCE 拦」。
- **现象**：实现与 S-09 是「域 OBSERVE 仍只记录不拦」。表内未写例外，读者可能理解为 high 一定拦。
- **建议**：补「（域 OBSERVE 例外：只记录）」。

### F11（信息）Console 表单校验改为应用层 400，OpenAPI 丢枚举 — ➖ 暂不处理（报告判定可接受/建议性）

- **位置**：`apps/console-platform/backend/src/muad_console_platform/api/skills.py`（`risk_level: Annotated[str | None, Form()]`，pattern 已移除）。
- **现象**：为统一 400 + `{"field":"risk_level"}`  sacrificing 了 OpenAPI schema 的枚举约束。
- **建议**：可接受；若需要，补 `openapi_extra`/示例或在契约测试中固定 400 行为（现有 TASK-009 测试已覆盖 400，保留即可）。

### F12（信息）部署默认不拦，依赖显式配置 — ✅ 已修复，待复核

- **位置**：`.env.example` 无任何 `MUAD_ADJUDICATION_*` 键；`from_env` 默认 `OBSERVE`；`docs/operations/adjudication-backend-integration.md:184` 的默认值列还标成 ENFORCE（见 F16）。
- **现象**：按示例部署即处于「只记录不拦」。
- **建议**：在 `.env.example` 与 `docs/operations/adjudication-backend-integration.md` 明确「生产必须显式 `MUAD_ADJUDICATION_MODE=ENFORCE`」，避免误以为默认已拦截。

### F13（中）worker 任务通道未同步 prompt-skill 上下文抬升 — ✅ 已修复，待复核（改为按 skill 自身声明风险抬升）

- **位置**：`agentic/tools.py:489-491`（仅 `_is_skill_call` 抬升）vs runtime `executor.py:3230,3248`（`load_skill`/`read_skill_resource` 也抬升）。`.issues.md` 2026-12-17 的修复只落在 runtime。
- **现象**：AGENTIC 任务加载高危 prompt skill 后，**父 Run** 的 `effective_risk` 仍是 normal；随后执行的 shell 等命令在 `HIGH_RISK_ONLY` 档位按 normal 被跳过，不进送审。（注：agentic 里真正 `execute` skill 时会新建子任务，并把「父风险 ∪ skill 风险」写进子任务快照 `effective_risk`（`worker/agentic_skills.py:652-655`），因此该子任务本身不算缺口；缺口在「父 Run 内的后续命令」。）
- **影响**：高危 prompt skill 的「上下文内命令强制送审」在任务通道存在缺口（交互通道 runtime 已覆盖）。
- **建议**：把「skill 上下文调用」判定（`execute`/`load_skill`/`read_skill_resource`）下沉到共享模块，worker 复用；或至少在 worker 对 `load_skill` 按 skill 风险抬升父 Run。

> **二次复核（2026-12-21）**：❌ 修复无效。`agentic/tools.py` 虽把 `load_skill`/`read_skill_resource` 纳入 `_is_skill_call`，但抬升仍用 `decision.risk`；`RiskDomainResolver.resolve` 只在 `execute + target=skill` 时读 `skill_risk`，这两个工具走通道分支。实测：`load_skill({"skill_key":"x"}, skill_risk="high") -> domain=task risk=normal`、`read_skill_resource(...) -> domain=task risk=normal`，故 `_raise_local_risk(current,"normal")` 为空操作。详见 §10.1。

### F14（中）Console 改标权限前后端不一致 — ✅ 已修复，待复核

- **位置**：`skill_service.py:974`（`_require_skill_mutable` 允许 ADMIN 来源 skill 由 ADMIN/BUILDER 编辑，含 `risk_level`）vs 前端 `SkillPage.tsx:64`（`canManage = role === 'ADMIN'`，仅 ADMIN 显示改标入口）。
- **现象**：BUILDER 可通过 `PUT /skills/{id}` 直接把高危改为 normal，绕过 UI 门控。
- **影响**：高危强制送审可被降级关闭，安全边界实际由前端承担。
- **建议**：先定产品口径——若改标限 ADMIN，service 层对 `risk_level` 变更加角色校验；若不限，前端放开。TASK-009 只规定了 400 校验与审计，未涉及角色。

### F15（高·文档）runbook 迁移基线整段过期 — ✅ 已修复，待复核

- **位置**：`docs/operations/adjudication-backend-integration.md:590-606`。
- **现象**：文档写「合并为 `0069_adjudication_consolidated`、`down_revision=0067`、单头 0069、`stamp --purge 0069`」；实际是 `0071`（`down_revision=0070`）+ `0072`，head=`0072`，且 main 上的 `0069` 是 `delivery_completion`。
- **影响**：对已升级到 0072 的库执行 `stamp --purge 0069` 会把版本表回退，随后 `upgrade head` 重放 0070/0071/0072 → 列/索引重复创建，**阻塞升级**。
- **建议**：整节改为 `…0067→0068→0069→0070→0071→0072`、head=0072、基线 `stamp --purge 0070`；发布前用「空库 + 存量库」各演练一次。

### F16（中）文档默认档位与代码相反 — ✅ 已修复，待复核

- **位置**：`docs/operations/adjudication-backend-integration.md:184`（`MUAD_ADJUDICATION_MODE` 默认列粗体 **ENFORCE**）、`...backend.design.md:279` 同；代码 `settings.py:183` 默认 **OBSERVE**。
- **影响**：与 F12 同一风险——运维按文档以为默认拦截，实际只观察不拦。
- **建议**：文档默认值改 OBSERVE，并注明「dataclass/快照段缺省为 ENFORCE（严格兜底）」。

### F17（轻微）FAIL_OPEN 的 `skip_reason` 与「空串=真实送审」语义冲突 — ✅ 已修复，待复核

- **位置**：`settings.py:266-267`（FAIL_OPEN→`EXECUTE_UNREVIEWED`）+ `policy.py:430-436`（非 OBSERVE/OFF 时记 `skip_reason=""`）。
- **现象**：ENFORCE 下后端不可用走 FAIL_OPEN 时，也记空串，与「空串=真实送审」约定重叠。
- **影响**：`decision=execute_unreviewed` 仍可区分，但仅按 `skip_reason` 统计会混淆。
- **建议**：为 FAIL_OPEN 单独取 `skip_reason`（如 `backend_fail_open`）。

### F18（轻微）`SkillExecutionRequest` 默认 normal 与「缺失按 high」注释矛盾 — ✅ 已修复，待复核

- **位置**：`packages/agent-core/src/muad_agent_core/skill/contracts.py:189`（`risk_level: str = "normal"`），`__post_init__` 只把非法值改 high。
- **现状**：四处 skill 执行构造（`runtime skill_tools.py:1098`、`worker agentic_skills.py:177`、`worker executor.py:421`，以及通用 shell 的 `sandbox/workspace_shell.py:217`）——前三处均显式传了风险，**当前无实际绕过**。
- **影响**：默认值与 RULE-D7「缺失按 high」的注释相反；未来新增调用点漏传即 fail-open，会跳过 agent-core 沙箱门禁（`skill/sandboxed.py:513-524`）。
- **建议**：默认改 `"high"` 或设为必填。

### F19（信息）非命令型外部工具在 ENFORCE 下判 `intent_unknown` — ✅ 已修复，待复核

- **位置**：`domain_resolver.py:84-86`；设计 D-4 明确「本期缩为『工具参数无可审文本即 unknown』」。
- **现象**：MCP/http 等 EXTERNAL 写调用若没有 command/`command_field` 文本 → `intent_unknown` → 无人值守拒绝、交互转人工。
- **建议**：属设计取舍，非缺陷；在 runbook 写明该影响面，避免上线后被误判为故障。

### F20（低）创建期预扫的生效条件与文本口径 — ✅ 已修复，待复核

- **位置**：`task_command_preflight.py:57-66`（用 `effective_mode("task")`）、`:42`（固定 `--command/--cmd` + 整段 argv）vs runtime `executor.py:3255-3267`（契约 `command_field`）。
- **现象**：默认 `from_env` 为 OBSERVE → 创建期预扫默认不生效，只有 `MODE_TASK=ENFORCE` 才拦；预扫里的 `HIGH_RISK_ONLY` 分支对 task 域不可达（`validate` 禁止该域配此档）。预扫文本口径比运行期宽（宁严勿漏），可能误拒含命令字样的普通文本。
- **建议**：文档写明「建单即拦」需显式把 task 域配 ENFORCE；如需精确，预扫也读取已解析的 `command_field`。

### F21（轻微）`risk_level` 维度无索引 — ➖ 暂不处理（报告判定可接受/建议性）

- **位置**：`0072` 迁移（`skill.risk_level`、`tool_call_audit.risk_level` 均无索引；`0071` 已给 `(tenant_id, adjudication_decision)` 建索引）。
- **现象**：按风险维度查「高危未审」需附加过滤/全表扫描。
- **建议**：按实际查询量决定是否补 `(tenant_id, risk_level)` 之类索引。

### F22（轻微）`0071` 文件头注释自相矛盾 — ✅ 已修复，待复核

- **位置**：`migrations/versions/0071_adjudication_consolidated.py:23`。
- **现象**：注释「接在 main 的 0067 之后」与下一行 `down_revision="0070"` 相左（括号内有解释，但首句易误读）。
- **建议**：改为「原定 0069，因 main 已占用，改挂 0070 之后」。

### F23（轻微·文档）任务文档与设计仍写迁移 0070 — ✅ 已修复，待复核

- **位置**：任务文档 `.md:84`、`:105`（TASK-003 标题「数据库迁移 0070」）、`...backend.design.md:206-214`。
- **建议**：统一改为 `0071 + 0072`（TASK-003 的 Paths 已是 `0072`，只剩标题/正文）。

---

## 5. 文档与实现漂移清单

| 文档位置 | 文档表述 | 代码事实 | 建议 |
|---|---|---|---|
| `settings.py:4-5` docstring | `from_env`/`parse` 默认 OBSERVE | `parse` 默认 ENFORCE（`:141`） | 改 docstring（F2） |
| design §3.7.7 | 启动装配时 `validate()` | 仅 `resolver.py:28` 惰性调用 | 实现启动校验（F1） |
| design D-1 | worker/runtime 全部改走 resolver | runtime 2 处 `from_env`（`run_service.py:909`、`executor.py:3344`） | 改代码或改表述（F3） |
| `docs/...integration.md:590-606` | 迁移 0069 / `stamp --purge 0069` / 单头 0069 | 0071+0072，head=0072；main 的 0069 已是 delivery_completion | **整节重写**（F15，高危） |
| `docs/...integration.md:184`、design `:279` | `MUAD_ADJUDICATION_MODE` 默认 ENFORCE | `from_env` 默认 OBSERVE（`settings.py:183`） | 改默认值并注明 dataclass 缺省 ENFORCE（F16） |
| design `:206-214`、任务文档 `:84,105` | 新迁移 `0070` | `0071`（consolidated）+ `0072`（skill risk） | 改为 0071/0072（F23） |
| `0071_...py:23` | 注释「接在 0067 之后」 | `down_revision="0070"` | 改注释（F22） |
| PRD §4.3 表第 2 行 | 「按 ENFORCE 拦」 | 域 OBSERVE 例外 | 补例外说明（F10） |
| PRD §4.3 四档位 | 含 `MODE_EGRESS` | 无消费方（设计已注明本期不接） | PRD 标注「本期无触发点」（F9） |

> 任务文档本身在上一轮复核中已修正：TASK-001/004 Source 锚点 `#4.3 → #3.7.12`、TASK-004 `GREATEST → CASE`、TASK-010 前端路径、TASK-008 依赖补 TASK-007、声明测试补齐；本轮核对 **84/84 声明路径存在**，无需再改。

---

## 6. 走读方法与验证证据

### 6.1 范围与提交核对

```
git log --oneline 7179fbe..HEAD --not github/main     # 44（本需求）
git rev-list --count github/main..7179fbe             # 86（command-inspector，已归档）
git rev-list --count 7179fbe..github/main             # 138（mainline，已并入 main）
code-flow task status <任务文档>                       # 11 × done
```

### 6.2 静态核对

- 任务文档 Paths/Tests 存在性：**84/84 存在**（脚本逐个 `os.path.exists`）。
- 旧指标 `adjudication_unreviewed_total`：代码/文档命中 **0**；新指标定义与标签口径唯一。
- `adjudication.enabled` / `"enabled"` 在审核路径：**0 残留**；快照 v2 无 `enabled`。
- `GREATEST`：审核路径 **0 使用**（仅无关的整数计数场景）。
- `settle` 调用点：生产代码唯一入口在 `policy`，外部仅测试引用。
- 迁移链：`0070 → 0071 → 0072` 连续，无重号断链；`frozen_payload`/`parse` 键往返一致。
- 审计 JSONB：编译 `INSERT ... ON CONFLICT DO UPDATE` 校验 SET 子句只用两段列名（合法）。

### 6.3 动态验证

- 本机 `.venv` 实跑审核内核单测 **66 passed**：
  `test_settle_risk / test_observe_heuristics / test_degrade_matrix / test_unreviewed_metric / test_settings_domain_mode / test_risk_domain_resolver`。
- 无法本机执行（环境限制，非代码问题）：依赖 `asyncpg` 的迁移测试、依赖真实 PG 的审计写/Console API 测试；本机 `.venv` 为旧环境，缺新包 `muad_message_delivery`（`make`/CI 环境已装）。这些归属 **CI/acceptance**，本报告不对其结果下断言。
- Windows 上 `resource` 模块不可用，`tests/agent_runtime/*` 与导入 worker sandbox 链的用例需 Linux CI 覆盖（与任务文档声明一致）。
- 新增测试分布（`git diff --name-status github/main..HEAD -- tests`）：`tests/agent_core/adjudication/` 约 47 个、`tests/agent_runtime/` 4 个（policy 域/effective_risk/skill 快照/高危 fail-closed）、`console_skill`/`console_platform`/`frontend`/`migrations` 各若干；抽查的断言为真实行为断言（OBSERVE 只记录、HIGH_RISK_ONLY 过滤、冻结段 `schema_version==2` 且无 `enabled`、迁移真实升级/回填/downgrade），不是空跑。
- 覆盖缺口（建议补回归）：`forced_high + 域 OBSERVE` 组合、`_skip_not_high_risk` 早于 `_triggered` 的只读计数、FAIL_OPEN 的 `skip_reason`、非命令型外部工具的 `intent_unknown`、`MODE_TASK=OFF + MODE_SKILL=ENFORCE` 交叉、自定义 `command_field` 的「预扫 vs 运行期」一致性；前端契约测试目前只断言源码字符串，不验证渲染。

---

## 7. 已确认正确的关键点（不变量核对）

1. **全局 OFF 是总闸**：`MODE=OFF` 时任何 Run high 都不送审（`policy.py:177-179`），与 RULE-D1 一致。
2. **Run high 强制送审、OBSERVE 例外**：`policy.py:181-183` + S-09。
3. **`HIGH_RISK_ONLY` 仅 skill 域**：解析期 `validate()` 拒绝其他域。
4. **fail-safe 默认**：未知风险值、快照缺 `risk_level`、未知域档位 一律收敛到最严。
5. **只升不降**：抬升用 high 优先 `CASE`，续跑继承同会话最近值，均带租户过滤（runtime 侧）。
6. **先升再审**：高危 skill 的 `execute` 本身在 ENFORCE 下裁决；双层沙箱门禁独立于档位——agent-core `skill/sandboxed.py:517-523` 对 `risk_level=="high"` 且 runner 非 bwrap 抛 `SANDBOX_UNAVAILABLE`，worker `executor.py:407-414` 在送审后再校验一次。
7. **配置单一来源（worker 侧）**：`skill_command_adjudication.py:42`、`schedule_admission.py:652`、`agentic/tools.py:407`、`task_command_preflight.py:81` 均走 `AdjudicationConfigResolver`；runtime 残留 2 处见 F3。
8. **预扫同口径**：建单预扫与运行期共享 heuristics 与档位；`AGENTIC` skill 未定按 normal 兜底并在运行期权威判定（口径差异见 F20）。
9. **指标替换无双写**：旧指标彻底移除；`skip_reason` 枚举覆盖 off/observe/过滤。
10. **审计合并两坑已除**：JSONB 标量 null 折平 + 两段列名。
11. **Console 400 + 审计前后值**：改标校验与审计快照一致，读取默认 normal 符合设计（权限口径见 F14）。

---

## 8. 汇总表

| 编号 | 严重度 | 一句话 | 位置 |
|---|---|---|---|
| F1 | 中 | 启动期未 `validate()`，错配延迟暴露 | `resolver.py:28` |
| F2 | 中 | `parse`/裸构造 ENFORCE vs `from_env` OBSERVE，docstring 过时 | `settings.py:4,141,183` |
| F3 | 中 | runtime 两处 `from_env`，冻结点绕过 resolver/校验 | `run_service.py:909`、`executor.py:3344` |
| F13 | 中 | worker 未对 `load_skill` 抬升风险，任务通道有缺口 | `agentic/tools.py:489` |
| F4 | 低-中 | worker 抬升 SQL 缺 tenant 过滤 | `skill_command_adjudication.py:112` |
| F5 | 低 | `MODE_TASK=OFF` 交叉覆盖 `MODE_SKILL` 未文档化 | `skill_command_adjudication.py:257` |
| F6 | 低 | HIGH_RISK_ONLY 下 allow 指标被非触发调用稀释 | `policy.py:233,330` |
| F8 | 低 | DB 无 CHECK；读/执行非法值处理不对称 | `0072_*.py`、`skill_service.py` |
| F9 | 低 | `MODE_EGRESS` 无消费方（本期有意） | `settings.py`/`domain_resolver.py` |
| F7 | 信息 | `risk_level` 双重默认值 | `policy.py:108,420` |
| F10 | 信息 | PRD 优先级表缺 OBSERVE 例外 | `.prd.md §4.3` |
| F11 | 信息 | Console Form 去 pattern，OpenAPI 丢枚举 | `api/skills.py` |
| F12 | 信息 | 默认 OBSERVE，部署需显式 ENFORCE | `.env.example`、runbook:184 |
| F14 | 中 | Console 改标：BUILDER 可绕 UI 将高危降级 | `skill_service.py:974`、`SkillPage.tsx:64` |
| F15 | 高·文档 | runbook 迁移基线/`stamp` 命令过期，会阻塞升级 | `docs/...:590-606` |
| F16 | 中 | 文档默认档位 ENFORCE vs 代码 OBSERVE | `docs/...:184`、design `:279` |
| F17 | 轻微 | FAIL_OPEN 记空 `skip_reason`，与「空串=送审」冲突 | `settings.py:266`、`policy.py:431` |
| F18 | 轻微 | `SkillExecutionRequest.risk_level` 默认 normal，与注释矛盾 | `skill/contracts.py:189` |
| F19 | 信息 | 非命令型外部工具在 ENFORCE 下判 unknown（设计有意） | `domain_resolver.py:84` |
| F20 | 低 | 预扫默认不生效、文本口径偏宽 | `task_command_preflight.py:42,57` |
| F21 | 轻微 | `risk_level` 维度无索引 | `0072` |
| F22 | 轻微 | `0071` 注释与 `down_revision` 不一致 | `0071_...py:23` |
| F23 | 轻微·文档 | 任务文档/设计仍写迁移 0070 | 任务文档 `:84,105`、design `:206-214` |

**总体判断**：代码实现与 PRD/设计高度一致，核心安全不变量成立，可进入完整验收。**归档前必须处理 F15**（运维文档照做会阻塞升级）；F1–F3、F13、F14、F16 需先定「修代码还是改文档」；其余为口径优化与文档对齐。

---

## 9. 走读限制

- 未逐字阅读 22 个新增测试文件全文，仅抽查断言与覆盖面；测试有效性以 CI 全量结果为准。
- 未在真实 PostgreSQL 上执行迁移、审计写、Console API 测试（本机无 PG/缺依赖），相关结论为静态推演 + SQL 编译验证。
- 前端交互与 i18n 文案的视觉/交互效果未在浏览器验证，人工场景执行仍以 `.scenarios.md` 为准。
- 历史 issue 的修复效果只复核了当前代码路径，未重放当时 trace。

---

## 10. 第二轮复核（提交 `147288cb`）

### 10.1 F13 修复无效（代码缺陷，待开发者）

- `agentic/tools.py` 把 `load_skill`/`read_skill_resource` 纳入 `_is_skill_call`，但抬升仍用 `decision.risk`；
- `RiskDomainResolver.resolve` 只在 `execute + target=skill` 时读取 `skill_risk`，这两个工具落入通道分支；
- 实测（`.venv`，agent-core）：`load_skill({"skill_key":"x"}, skill_risk="high") -> domain=task risk=normal`；`read_skill_resource(...) -> domain=task risk=normal`；
- 结论：`_raise_local_risk(current, "normal")` 是空操作，F13 缺口仍在。

建议：抬升改用 skill 自身声明、缺失/非法按 high，如 `self.effective_risk = _raise_local_risk(self.effective_risk, normalize_risk(self._skill_risk(call)))`，并补 worker 单测（加载高危 skill 后 `effective_risk == "high"`）。

### 10.2 新发现

| 编号 | 严重度 | 问题 | 位置 | 状态 |
|---|---|---|---|---|
| F24 | 低 | `main.py` 重复调用 `AdjudicationConfigResolver.resolve()`（注释也重复） | `apps/agent-runtime/.../main.py:865,871` | 待开发者 |
| F25 | 中·文档 | PRD ②「MODE_TASK=OFF 优先级高于 Run high」与代码及 §4.3 相反 | `.prd.md:108` | ✅ 本次已改 |
| F26 | 中·文档 | Console 读取改 fail-safe high 后 design/任务文档未同步；前端缺省仍 normal | `design:261`、任务文档 `:390`、前端 `normalizeSkillRisk` | 文档已改；前端待开发者 |
| F27 | 低·文档 | runbook 迁移章节末尾仍写 `stamp 0069` | `docs/...:611` | ✅ 本次已改 |
| F28 | 中 | 修复缺回归测试：F1/F3/F4/F6/F7/F13/F14/F17/F18/F20 无对应用例 | `tests/` | 待开发者 |

验证：本机实跑审核内核 383 个用例通过（3 个文件因 `.venv` 缺 `muad_message_delivery` 无法收集，属既有环境问题）；F13 的抬升用例、F14 的 403 用例缺失。

### 10.3 开发者待办（按优先级）

1. **F13**：按 §10.1 重做并补单测（高）。
2. **F1 残留**：执行期对冻结设置补 `validate()`（中）。
3. **F28**：为 F1/F3/F4/F6/F13/F14/F17/F18/F20 补回归测试（中）。
4. **F26**：前端 `normalizeSkillRisk` 缺省对齐 fail-safe high（低）。
5. **F24**：删除 `main.py` 重复的 `resolve()` 与重复注释（低）。

---

## 12. 第三轮复核（提交 `6e65e522`）

### 12.1 已确认修好

- **F13 ✅**：抬升改为 `normalize_risk(self._skill_risk(call))`，`load_skill`/`read_skill_resource` 均按 skill 自身风险抬升、缺失/非法 fail-safe high；`test_task_scope_risk_raise.py` 是行为断言（含未知 skill → high）。
- **F1 ✅**：`_adjudication_policy` 对冻结设置补 `settings.validate()`（与 `resolver.resolve()` 内校验重复一次，无害）；`test_runtime_config_wiring.py` 覆盖启动校验与「不再直接 `from_env()`」。
- **F24 ✅**：`main.py` 重复的 `AdjudicationConfigResolver.resolve()` 与重复注释已删。
- **F28 ✅（除 F30）**：F4（SQL tenant 断言）、F6（只读不记/触发才记）、F14（403）、F17（`backend_fail_open`）、F18（默认 high）、F20（`command_field` 预扫）均补了用例，断言为行为/SQL 级。

### 12.2 新发现

| 编号 | 严重度 | 问题 | 位置 | 状态 |
|---|---|---|---|---|
| F29 | 中-高·代码 | `from_env` 的 `mode_skill` **无条件**回落 `HIGH_RISK_ONLY`，与模块 docstring「显式值优先，未配继承全局」及 PRD FEAT-02、design:280、runbook:185 的「域未配继承全局」矛盾。只设 `MUAD_ADJUDICATION_MODE=ENFORCE` 时 skill 域实际是 `HIGH_RISK_ONLY`（normal skill 不审），与配置意图相反，属 fail-open。 | `settings.py:8` vs `:198-199` | ✅ 已修复，待复核（§13） |
| F30 | 高·测试红 | `RiskBadge` 默认改成 fail-safe high 后，契约测试仍断言旧串 `value === 'high' ? 'high' : 'normal'`；本机 `pytest tests/frontend/test_skill_risk_ui_contract.py` **1 failed / 8 passed**。 | `tests/frontend/test_skill_risk_ui_contract.py:54` | ✅ 已修复，待复核（§13） |

> F29 建议：`from_env` 区分「完全未配置任何 `MUAD_ADJUDICATION_*` → OBSERVE + skill `HIGH_RISK_ONLY`」与「显式配置了全局 → 域未配继承全局」；或把 skill 默认改为 `None`（继承），仅在完全未配置时特判。

### 12.3 验证记录

- `pytest tests/agent_core/adjudication`（排除 6 个需 worker/runtime 的本地不可收集文件）+ `test_configuration_inventory`：**389 passed, 8 skipped**。
- `pytest tests/frontend/test_skill_risk_ui_contract.py`：**1 failed / 8 passed**（F30）。
- `tests/frontend` 其余失败多为 Windows GBK 解码 / 缺 node 的 setup 错误，与本需求无关。

---

## 11. 第二轮待办处理结果（2026-12-21）

- **F13（高）**：抬升改用 skill 自身声明风险（`normalize_risk(self._skill_risk(call))`），不再用 `decision.risk`；`load_skill`/`read_skill_resource` 已覆盖。回归：`tests/agent_core/adjudication/test_task_scope_risk_raise.py`。
- **F1 残留（中）**：`_frozen_tool_policy` 对冻结设置补 `settings.validate()`，执行期不再放过非法配置。回归：`test_runtime_config_wiring.py`。
- **F28（中）**：F1/F3/F4/F6/F13/F14/F17/F18/F20 的回归测试已补齐（`test_degrade_matrix.py`、`test_task_preflight.py`、`test_skill_adjudication_sql.py`、`test_skill_execution_default.py`、`test_runtime_config_wiring.py`、`test_task_scope_risk_raise.py`、`test_skill_risk_api.py`）。
- **F26（低）**：前端 `normalizeSkillRisk` 缺省改为 fail-safe high，与后端读取/运行期一致。
- **F24（低）**：删除 `main.py` 重复的 `AdjudicationConfigResolver.resolve()` 与重复注释。

以上均为「✅ 已修复，待复核」，测试在 CI 全量验证。

> **第三轮复核（提交 `6e65e522`）结论见 §12**：F13/F1/F24/F28 已确认有效；F26 的契约测试未同步（F30，本机红）；另发现 F29（`from_env` 的 skill 默认与「未配继承全局」矛盾）。

---

## 13. 第三轮待办处理结果（2026-12-21，未推送）

- **F30（高·测试红）**：`tests/frontend/test_skill_risk_ui_contract.py` 断言同步为
  `value === 'normal' ? 'normal' : 'high'`，与 `RiskBadge` 的 fail-safe high 一致；本地该文件 **8 passed**。
- **F29（中-高·代码/文档矛盾）**：`from_env` 改为「完全未配置任何 `MUAD_ADJUDICATION_*` →
  全局 `OBSERVE` + skill 域 `HIGH_RISK_ONLY`；一旦显式配置任意一项，未配置的域档位继承全局 `MODE`」。
  只设 `MUAD_ADJUDICATION_MODE=ENFORCE` 时 skill 域现在继承 `ENFORCE`，不再被静默降成 `HIGH_RISK_ONLY`。
  回归：`test_settings_domain_mode.py` 新增 3 例（完全未配置 / 只设全局 / 全局+显式域）。

> 按用户要求，本轮修改**未推送**；等复核通过后再完整跑一遍测试并推送。

---

## 14. 第四轮复核（提交 `530db2b1`）

### 14.1 已确认修好

- **F30 ✅**：`tests/frontend/test_skill_risk_ui_contract.py` 断言已同步为 `value === 'normal' ? 'normal' : 'high'`，与 `RiskBadge` 的 fail-safe high 一致；本机该文件 **8 passed**。
- **F29 主路径 ✅**：`from_env` 现在区分「完全未配置任何 `MUAD_ADJUDICATION_*` → 全局 `OBSERVE` + skill `HIGH_RISK_ONLY`」与「显式配置后各域继承全局」；只设 `MODE=ENFORCE` 时 skill 继承 `ENFORCE`。`test_settings_domain_mode.py` 新增 3 例（完全未配置 / 只设全局 / 全局+显式域）。

### 14.2 新发现

| 编号 | 严重度 | 问题 | 位置 | 状态 |
|---|---|---|---|---|
| F31 | 低-中·代码 | `configured` 以**前缀** `MUAD_ADJUDICATION_` 判定，只设 `MUAD_ADJUDICATION_BACKEND` / `_SO_PATH` / `_SO_TIMEOUT_SECONDS` / `_VERIFY_BUILTIN` 也会关掉部署默认：skill 域从 `HIGH_RISK_ONLY` 变为继承全局 `OBSERVE`（高危不再拦）。runbook §7.3 切换步骤正是「只设 BACKEND + SO_PATH」的口径。建议把判定收窄到 `MODE` / `MODE_*` 键，并补「只设 backend」用例。 | `settings.py:180`、`:204-208` | ✅ 已修复，待复核（§15） |

### 14.3 行为变化提示（非缺陷）

- 按 runbook「完整 `.env` 示例」（只设 `MODE=ENFORCE`、未设 `MODE_SKILL`）部署时，skill 域现在继承 `ENFORCE`（此前是 `HIGH_RISK_ONLY`），normal skill 命令也会送审——审核量与 MCP 成本上升。若仍要「只审高危」，示例应显式加 `MUAD_ADJUDICATION_MODE_SKILL=HIGH_RISK_ONLY`，并在升级说明点明该变化。

### 14.4 验证记录

- `tests/agent_core/adjudication`（排除 6 个本地不可收集文件）+ `test_configuration_inventory`：**392 passed, 8 skipped**。
- `test_settings_domain_mode.py` + `test_settings_freeze.py` + `test_skill_risk_ui_contract.py`：**33 passed**。

---

## 15. 第四轮待办处理结果（2026-12-21，未推送）

- **F31（低-中·代码）**：`configured` 收窄到档位键 `MODE` / `MODE_SKILL/CHAT/TASK/EGRESS`
  （`_SCOPING_ENV_KEYS`）；只设 `BACKEND` / `SO_PATH` / `SO_TIMEOUT_SECONDS` / `VERIFY_BUILTIN`
  时不再关掉部署默认，skill 域保持 `HIGH_RISK_ONLY`。回归：新增「只设 BACKEND」「只设 SO_PATH」两例。
- **文档提醒（非缺陷）**：runbook 的完整 `.env` 示例显式写上 `MUAD_ADJUDICATION_MODE_SKILL=HIGH_RISK_ONLY`
  并加注「设了全局 MODE 后未显式配置的域会继承它，normal skill 也会送审」；§7.3 切换步骤补了
  升级行为变化说明（只设通路键时 skill 仍只审高危；另设 `MODE`/`MODE_*` 才继承全局）。

> 按用户要求，本轮修改**未推送**；复核通过后再完整跑一遍测试并推送。

---

## 16. 第五轮复核（提交 `db06bf6e`）

### 16.1 复核结论

- **F31 ✅ 修复有效**。实测（`from_env`）：
  `{}` → `OBSERVE / HIGH_RISK_ONLY`；`{BACKEND:so}` → `OBSERVE / HIGH_RISK_ONLY`；`{SO_PATH:/x}` → `OBSERVE / HIGH_RISK_ONLY`；`{VERIFY_BUILTIN:1}` → `OBSERVE / HIGH_RISK_ONLY`；`{MODE:ENFORCE}` → `ENFORCE / ENFORCE`；`{MODE_SKILL:OFF}` → `OBSERVE / OFF`。新增「只设 BACKEND」「只设 SO_PATH」两例覆盖。
- **runbook 同步 ✅**：完整 `.env` 示例显式 `MODE_SKILL=HIGH_RISK_ONLY` 并注明继承规则；§7.3 补齐升级行为变化说明。

### 16.2 残留（轻微·注释，待开发者）

- **F32**：`settings.py` 模块头 docstring 仍写「完全未配置任何 `MUAD_ADJUDICATION_*` … 一旦显式配置任意一项」，与实现（仅按档位键 `_SCOPING_ENV_KEYS` 判定）不一致。~~已同步 `backend.design.md` 的变量表；代码注释因会触发行号漂移、需重生成配置清单，留给开发者随下次改动一并处理。~~ ✅ **已修复，待复核**（§17）：docstring 改为「未配置任何**档位键**（`MODE` / `MODE_SKILL/CHAT/TASK/EGRESS`）…；一旦显式配置了档位键…（只设 `BACKEND` / `SO_PATH` 等通路键不算决定审核范围）」，同步重生成 `docs/configuration-inventory.csv`。

### 16.3 验证记录

- 干净工作区：`tests/agent_core/adjudication`（排除 6 个本地不可收集文件）+ `test_configuration_inventory`：**394 passed, 8 skipped**。
- `test_settings_domain_mode.py` + `test_settings_freeze.py` + `test_skill_risk_ui_contract.py` + inventory：**32 passed**。

---

## 17. 第六轮处理（F32 + 完整测试暴露的 F18 回归，2026-12-21，未推送）

### 17.1 F32 ✅ 已修复

- `settings.py` 模块头 docstring 的 `from_env()` 条目改为档位键口径：「未配置任何**档位键**（`MODE` / `MODE_SKILL/CHAT/TASK/EGRESS`）…；一旦显式配置了档位键，未显式设置的域档位继承全局 `MODE`（只设 `BACKEND` / `SO_PATH` 等通路键不算决定审核范围）」，与 `_SCOPING_ENV_KEYS` 判定一致。
- docstring 增 1 行触发配置清单行号漂移，已重跑 `scripts/regen_config_inventory.py`（3387 行，25 处 +1），`test_configuration_inventory` 通过。

### 17.2 F18 的回归（完整测试暴露，非 F32 引入）

- **现象**：F18 把 `SkillExecutionRequest.risk_level` 缺省改为 `"high"`（fail-safe），但若干既有测试用 `DevUnsafeRunner` 且不传 `risk_level`，被 `_require_isolated_for_risk` 判为高危后拒绝：
  - `test_sandboxed_skill_executor.py`：19 例 `high-risk skill requires bwrap isolation (runner=dev-unsafe)`；
  - `test_high_risk_sandbox.py::test_request_risk_defaults_and_normalizes`：仍断言缺省 `normal`；
  - `test_skill_egress_binding.py::test_dev_unsafe_runs_host_launcher_without_sandbox_mount` 等。
- **判定**：产品侧默认 high 是正确方向（F18 本意，防未来漏传 fail-open）；`sandbox/workspace_shell.py` 的 `SkillExecutionRequest` 只走 `_run_controlled`、不经过 `_require_isolated_for_risk`，默认 high 对普通 shell 无行为影响。因此**修测试口径，不改产品默认**：
  - `test_high_risk_sandbox.py`：缺省断言改为 `high`，并保留显式 `normal`/`high` 归一化断言；
  - `test_sandboxed_skill_executor.py`：`_request` 辅助显式 `risk_level="normal"`（该文件只测执行器路径/环境/输出/协议，RULE-D7 门禁用例在 `test_high_risk_sandbox.py`）；
  - `test_skill_egress_binding.py`：4 处执行构造显式 `risk_level="normal"`。
- CI 此前 17/17 全绿不覆盖这份改动（尚未推送），故该回归只在本次完整本地跑中暴露。

### 17.3 完整测试结果（本地 Windows，无 PG/Redis/bwrap）

- 集合：`tests/agent_core` + `tests/console_skill` + `tests/frontend/test_skill_risk_ui_contract.py` + `tests/test_configuration_inventory.py` + `tests/agent_runtime/test_audit_upsert_sql.py` + `tests/agent_runtime/test_workspace_shell_tool.py`。
- 结果：**1077 passed, 78 failed, 92 skipped**；78 个失败**全部为本地环境限制**，无一会因审核/风险改动而失败：
  - `sandbox mount source must be absolute: '\usr'`、`bwrap probe failed [WinError 193]`：Windows 无 bwrap（`test_sandboxed_skill_executor`、`test_sandbox_runner`、`test_workspace_shell_tool`、`test_skill_egress_binding`、`test_draft_shell_limits`）；
  - `os.killpg` / `asyncio.start_unix_server`：POSIX-only API（`test_skill_executor`、`test_skill_egress_binding`、`egress_ipc`）；
  - `WinError 1314`（符号链接需管理员权限）：`test_skill_output_path`、`test_sandboxed_skill_executor` 的 collect_outputs 用例；
  - `REDIS_URL is required`：本地无 Redis（`test_workspace_shell_tool` 2 例）；
  - CRLF 换行断言（`test_skill_context_window`）、浮点计时抖动（`test_runner` 3 例）。
- 与本次改动直接相关的集合全部通过：`tests/test_configuration_inventory.py`、`tests/agent_core/adjudication`（426 passed, 8 skipped）、`tests/console_skill`、`tests/frontend/test_skill_risk_ui_contract.py`、`tests/agent_runtime/test_audit_upsert_sql.py`。
- 依赖 PG/Redis 的 `tests/migrations`、`tests/agent_runtime/test_run_service.py` 等本地无法初始化（`DATABASE_URL is required`），按项目策略交 CI/验收容器执行。

> 仍未推送；等待第六轮复核与用户确认后再推送。
