---
{"version":1,"requirement":"high-risk-skill-scoped-adjudication"}
---

# Tasks: high-risk-skill-scoped-adjudication

<!--
需求：高危 skill 定向审核（命令审核范围收敛）。
设计见 ./high-risk-skill-scoped-adjudication.backend.design.md，前端设计见 ./high-risk-skill-scoped-adjudication.frontend.design.md，场景见 ./high-risk-skill-scoped-adjudication.scenarios.md，PRD 见 ./high-risk-skill-scoped-adjudication.prd.md。
依赖主线：TASK-001/003 并行 → 002（依赖 001）→ 004（依赖 001/003）、005（依赖 003）→ 006/007（依赖 001-005）、008（依赖 005/007，与 007 共用 worker/executor.py 故串行）→ 009（依赖 003/005）→ 010（依赖 009）→ 011（收尾，依赖 002/006/007）。
-->

## TASK-001: 配置模型：域档位 + 单一 Resolver（删除 enabled）

- **Status**: done
- **Depends**:
- **Source**: high-risk-skill-scoped-adjudication.backend.design.md#3.4.2, #3.7.12
- **Scenarios**: E-04, E-05, S-14, E-07
- **Spec-Refs**: rel/harness-rel#RULE-002
- **Paths**: packages/agent-core/src/muad_agent_core/adjudication/settings.py, packages/agent-core/src/muad_agent_core/adjudication/resolver.py, packages/agent-core/src/muad_agent_core/adjudication/__init__.py, packages/agent-core/src/muad_agent_core/adjudication/policy.py, tests/agent_core/adjudication/test_settings_domain_mode.py, tests/agent_core/adjudication/test_settings_freeze.py, tests/agent_core/adjudication/test_policy_evaluate_text.py, tests/agent_runtime/test_execution_audit.py, tests/agent_runtime/test_execution_defaults_settings.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"settings_domain_mode","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_settings_domain_mode.py","-q"],"timeout":180,"parallel":false},
  {"id":"settings_freeze","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_settings_freeze.py","-q"],"timeout":180,"parallel":false},
  {"id":"policy_evaluate_text","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_policy_evaluate_text.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

引入 `DomainMode`（ENFORCE/OBSERVE/OFF/HIGH_RISK_ONLY，仅 skill 域合法）与四个域档位字段 `mode_skill/mode_chat/mode_task/mode_egress`，新增 `effective_mode(domain)`（域显式优先、全局兜底）；新增单一 `AdjudicationConfigResolver`（优先 `parse(冻结快照)`，否则 `from_env()`）。删除 `enabled` 字段与 `MUAD_ADJUDICATION_ENABLED`，`MODE=OFF` 即关闭；`validate()` 在启动装配时校验 `HIGH_RISK_ONLY` 仅可用于 skill 域（否则 `ConfigError`）。`parse` 对旧快照缺域档位继承全局、未知档位回落 `ENFORCE`；新增 env `MUAD_ADJUDICATION_MODE_SKILL/CHAT/TASK/EGRESS`。同时清理 agent-core 读取点：`policy.py` 的 `self.settings.enabled` 判断、`settle` 的 `enabled` 分支改由 `mode is OFF` 覆盖（不改 `settle` 签名，签名变更在 TASK-002）。同步回归更新 `test_settings_freeze.py`/`test_policy_evaluate_text.py`；worker 侧 `test_skill_command_adjudication.py`/`test_skill_command_adjudicator_wiring.py`/`test_task_channel_policy.py` 归 TASK-007；`tests/agent_runtime/test_execution_audit.py`、`test_execution_defaults_settings.py` 依赖 `resource`，Windows 不可收集，改由 Linux CI/acceptance 覆盖。

### Spec Delta

```json
[
  {"id":"DELTA-001","op":"update","target":"rel/harness-rel","ref":"RULE-002","before":"审核开关（adjudication_mode / on_unavailable）属平台设置变更：租户级设置 + 按 agent 覆盖，随 Run 快照冻结只影响新 Run；任何模式/降级策略变更须落审计（操作者/时间/变更前后值），宽松档（OBSERVE/OFF/FAIL_OPEN）另打高危告警。","rule":"审核开关（全局 mode、各域档位 mode_skill/mode_chat/mode_task/mode_egress、on_unavailable）经单一配置解析器读取（本期为平台/环境变量，多租户运行期设置后置），随 Run 快照冻结只影响新 Run；审核优先级为全局 OFF 总闸 ＞ Run high ＞ 域档位 ＞ 全局兜底；HIGH_RISK_ONLY 仅 skill 域合法，配到其它域启动失败。任何模式/降级策略变更须落审计（操作者/时间/变更前后值），宽松档（OBSERVE/OFF/FAIL_OPEN）另打高危告警。","evidence":"PRD Q1/Q-D/Q-F、backend design §3.4.2/§3.7.12、scenarios E-04/E-05/S-14"}
]
```

### Log
- [2026-12-14] created (draft)

---
- [2026-12-15T04:11:36.791Z] started tests=e4a07a215edf

### Verification

- 2026-12-15T04:18:38.616Z PASS commands=3/3 executed=3 deduped=0 elapsed=36510ms tests=e4a07a215edf head=e0ac1f1e5adc dirty=1
  - settings_domain_mode PASS exit=0
  - settings_freeze PASS exit=0
  - policy_evaluate_text PASS exit=0
## TASK-002: 风险态 settle + 审核指标替换

- **Status**: done
- **Depends**: TASK-001
- **Source**: high-risk-skill-scoped-adjudication.backend.design.md#3.4.3, #3.5.2, #3.6.3
- **Scenarios**: S-02, S-03, S-09, S-10, S-15, E-03
- **Spec-Refs**: rel/harness-rel#RULE-002
- **Paths**: packages/agent-core/src/muad_agent_core/adjudication/settings.py, packages/agent-core/src/muad_agent_core/adjudication/policy.py, packages/agent-core/src/muad_agent_core/adjudication/metrics.py, tests/agent_core/adjudication/test_settle_risk.py, tests/agent_core/adjudication/test_observe_heuristics.py, tests/agent_core/adjudication/test_degrade_matrix.py, tests/agent_core/adjudication/test_unreviewed_metric.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"settle_risk","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_settle_risk.py","-q"],"timeout":180,"parallel":false},
  {"id":"observe_heuristics","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_observe_heuristics.py","-q"],"timeout":180,"parallel":false},
  {"id":"degrade_matrix","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_degrade_matrix.py","-q"],"timeout":180,"parallel":false},
  {"id":"unreviewed_metric","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_unreviewed_metric.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

`settle` 改为 `settle(mode, outcome, risk)`（纯函数，mode 为已算好的 effective_mode）：ENFORCE/HIGH_RISK_ONLY 按原矩阵；OBSERVE 只记录不拦（含高危）；OFF 放行。policy 触发层实现 `HIGH_RISK_ONLY` 过滤（normal → `skip_reason=not_high_risk_skill` 直接放行不调后端；skill 风险缺失按 high）。`_adjudicate_request` 的 heuristics 改为 ENFORCE/HIGH_RISK_ONLY 拦、OBSERVE 运行但只记录（`heuristic_hit` 落审计诊断/日志），no-op 旧逻辑修正。新指标 `adjudication_decisions_total{risk_level, decision, skip_reason}` 替换 `adjudication_unreviewed_total`（不双写）；明确审计列存后端原始裁决、指标 decision 含 `execute_unreviewed` 的差异。同步回归更新 `test_degrade_matrix.py`（旧 `settle(settings,outcome)` 签名）与 `test_unreviewed_metric.py`（旧指标名）。

### Spec Delta

```json
[]
```

### Log
- [2026-12-14] created (draft)

---
- [2026-12-15T04:19:13.574Z] started tests=145b097c19dd

### Verification

- 2026-12-15T04:31:33.067Z PASS commands=4/4 executed=4 deduped=0 elapsed=35720ms tests=145b097c19dd head=87d9a8825a5d dirty=1
  - settle_risk PASS exit=0
  - observe_heuristics PASS exit=0
  - degrade_matrix PASS exit=0
  - unreviewed_metric PASS exit=0
## TASK-003: 数据库迁移 0070（skill.risk_level / run.effective_risk / audit.risk_level）

- **Status**: done
- **Depends**:
- **Source**: high-risk-skill-scoped-adjudication.backend.design.md#3.3
- **Scenarios**: S-08, E-05
- **Spec-Refs**: persistence/harness-data#RULE-009
- **Paths**: migrations/versions/0072_skill_risk_and_run_effective_risk.py, tests/migrations/test_skill_risk_migration.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"skill_risk_migration","argv":[".venv/Scripts/python.exe","-m","pytest","tests/migrations/test_skill_risk_migration.py","-q"],"timeout":240,"parallel":false}
]
```

### Description

新增迁移 0072（接审核合并迁移 `0071_adjudication_consolidated`，保持单 head）：`control.skill.risk_level String(16) NOT NULL server_default 'normal'`（存量刷新 normal，Q2）；`runtime.run_record.effective_risk String(16) NULL`；`runtime.tool_call_audit.risk_level String(16) NULL`。三列均可空/有默认，兼容存量行，`downgrade` 逆序删除。**审核相关迁移（0071 与本迁移 0072）必须始终位于迁移链最后一个节点**：合并 main 若带入更高编号迁移，需重排 revision/down_revision 保证单 head 且审核迁移在链尾。

### Spec Delta

```json
[
  {"id":"DELTA-001","op":"update","target":"persistence/harness-data","ref":"RULE-009","before":"运行时工具审计表扩展审核字段：可空 adjudication_decision（allow/block/review/unavailable）、adjudicator_ref（<后端类型>:<标识>@<版本>，不含密钥）、final_command_hash（最终执行命令文本 hash）；control.mcp_server 增 capabilities 能力声明 JSONB（默认空数组，不含密钥）；新增列均兼容存量行、可回滚。","rule":"运行时工具审计表扩展审核字段：可空 adjudication_decision（allow/block/review/unavailable）、adjudicator_ref（<后端类型>:<标识>@<版本>，不含密钥）、final_command_hash（最终执行命令文本 hash）、risk_level（high/normal，可空=未审核）；control.mcp_server 增 capabilities 能力声明 JSONB（默认空数组，不含密钥）；新增列均兼容存量行、可回滚。","evidence":"backend design §3.3/§3.6.3、scenarios S-01/S-03"},
  {"id":"DELTA-002","op":"add","target":"persistence/harness-data","rule":"control.skill 增 risk_level（high/normal，缺省 normal，存量刷新 normal，写入仅接受这两个值）；runtime.run_record 增 effective_risk（high/normal，可空=尚未调用 skill，运行期只升不降）；审核相关迁移（含 mss-command-inspector-integration 的审核迁移与本需求迁移）必须始终位于 Alembic 迁移链最后一个节点（单 head），合并主线带入新迁移时须重排。","evidence":"PRD Q2/Q4/Q-E、backend design §3.3/§3.4.4、scenarios S-08/E-05"}
]
```

### Log
- [2026-12-14] created (draft)
- [2026-12-23] DELTA-001 由 RULE-008 改指 RULE-009：RULE-008 在 runtime-pg-io-reduction 归档后已占用为“压缩证据”规则，审计字段规则现为 RULE-009（本 Delta 的 before 与当前 RULE-009 原文一致）。

---
- [2026-12-15T04:32:15.061Z] started tests=33cc98d3be9d

### Verification

- 2026-12-15T04:34:42.987Z PASS commands=1/1 executed=1 deduped=0 elapsed=10366ms tests=33cc98d3be9d head=3f8b30f1e790 dirty=1
  - skill_risk_migration PASS exit=0
## TASK-004: RiskDomainResolver 与 Run effective_risk（前向 + 粘性）

- **Status**: done
- **Depends**: TASK-001, TASK-003
- **Source**: high-risk-skill-scoped-adjudication.backend.design.md#3.4.4, #3.5.3, #3.7.12
- **Scenarios**: S-07, B-01, B-04, B-06, B-07, E-06, E-08
- **Spec-Refs**: snapshot/harness-snapshot#RULE-snapshot-001
- **Paths**: packages/agent-core/src/muad_agent_core/adjudication/domain_resolver.py, apps/agent-runtime/src/muad_agent_runtime/application/run_effective_risk.py, tests/agent_core/adjudication/test_risk_domain_resolver.py, tests/agent_core/adjudication/test_run_effective_risk.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"risk_domain_resolver","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_risk_domain_resolver.py","-q"],"timeout":180,"parallel":false},
  {"id":"run_effective_risk","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_run_effective_risk.py","-q"],"timeout":240,"parallel":false}
]
```

### Description

新增 `RiskDomainResolver`：当前是 skill 执行 → `(skill, skill.risk_level)`；否则 Run `effective_risk` 非空（已前向进入 skill 窗口）→ `(skill, effective_risk)`；否则按 channel → `(chat|task, normal)`；命令文本提取失败 → `intent_unknown`（不归 high）。新增 `raise_effective_risk(session, run_id, skill_risk)`：`CASE WHEN effective_risk='high' OR :risk='high' THEN 'high' ELSE 'normal' END` 幂等只升不降（勿用 `GREATEST`：text 按字典序 `'normal'>'high'` 会永远升不到 high），落 `run_record.effective_risk`；崩溃恢复直接读该列重建前向窗口。落实优先级：全局 OFF 总闸 ＞ Run high 强制送审（域 OFF 跳过不了）＞ 域档位 ＞ 全局兜底；注意与 `intent_unknown`（B 维度）和 skill 风险缺失→high（A 维度）区分。

### Spec Delta

```json
[]
```

### Log
- [2026-12-14] created (draft)

---
- [2026-12-15T04:35:10.467Z] started tests=dad6112b3825

### Verification

- 2026-12-15T04:45:25.488Z PASS commands=2/2 executed=2 deduped=0 elapsed=19626ms tests=4e79f946592f head=3ff97bbbbfaa dirty=1 tests-changed
  - risk_domain_resolver PASS exit=0
  - run_effective_risk PASS exit=0
## TASK-005: skill 风险标记模型与快照传播

- **Status**: done
- **Depends**: TASK-003
- **Source**: high-risk-skill-scoped-adjudication.backend.design.md#3.3, #3.5.1, #3.7.1
- **Scenarios**: S-01, S-08, B-05, E-05
- **Spec-Refs**: snapshot/harness-snapshot#RULE-010, persistence/harness-data#RULE-009
- **Paths**: apps/console-platform/backend/src/muad_console_platform/infrastructure/models/control.py, apps/console-platform/backend/src/muad_console_platform/application/dto.py, apps/console-platform/backend/src/muad_console_platform/application/skill_service.py, packages/contracts/src/muad_contracts/snapshot.py, packages/contracts/src/muad_contracts/scheduling.py, apps/agent-worker/src/muad_agent_worker/application/schedule_admission.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, tests/console_skill/test_skill_risk_model.py, tests/agent_runtime/test_skill_risk_snapshot.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"skill_risk_model","argv":[".venv/Scripts/python.exe","-m","pytest","tests/console_skill/test_skill_risk_model.py","-q"],"timeout":180,"parallel":false},
  {"id":"skill_risk_snapshot","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_runtime/test_skill_risk_snapshot.py","-q"],"timeout":240,"parallel":false}
]
```

### Description

`Skill` ORM 加 `risk_level`；DTO（`SkillUpdateRequest/SkillListItem/SkillDetail`）加字段并校验 high/normal。快照 v3 `_skill_entry` 与 v4 `SnapshotSkill` 加 `risk_level`（缺省 high fail-safe）；`slot`/`_snapshot_skills` 与 `run_service` 快照构造传播；`RuntimeSnapshot.skill_catalog_json` 需带 risk（AGENTIC/chat 动态 skill 用），缺失按 high。`policy.adjudication` 冻结段新增域档位与 `schema_version`（旧段缺域档位继承全局、未知档位 ENFORCE）。**同步移除快照与构造里的旧 `enabled` 字段**（改由域档位/mode 表达，`run_service`、`schedule_admission` 快照构造一起改）。改标落审计（操作者/前后值）。

### Spec Delta

```json
[
  {"id":"DELTA-001","op":"update","target":"snapshot/harness-snapshot","ref":"RULE-010","before":"SnapshotSkill 必须冻结正式 key 字段（来自 ResolvedSkill.key），catalog/提示词/执行路由/子 Task 快照统一使用；不得从 frontmatter.key 推断。","rule":"SnapshotSkill 必须冻结正式 key 字段（来自 ResolvedSkill.key）与 risk_level（high/normal，缺失按 high），catalog/提示词/执行路由/子 Task 快照统一使用；不得从 frontmatter.key 推断 key 或 risk_level。","evidence":"PRD FEAT-01、backend design §3.3/§3.5.1、scenarios S-01/E-05"}
]
```

### Log
- [2026-12-14] created (draft)

---
- [2026-12-15T04:45:43.816Z] started tests=1fa40d02f79d

### Verification

- 2026-12-15T05:10:55.519Z PASS commands=2/2 executed=2 deduped=0 elapsed=28538ms tests=1fa40d02f79d head=a399072df8bc dirty=1
  - skill_risk_model PASS exit=0
  - skill_risk_snapshot PASS exit=0
## TASK-006: agent-runtime 接线（高危 fail-closed + 域档位 + 强制送审）

- **Status**: done
- **Depends**: TASK-001, TASK-002, TASK-004, TASK-005
- **Source**: high-risk-skill-scoped-adjudication.backend.design.md#3.4.4, #3.5.2, #3.7.4
- **Scenarios**: S-04, S-05, S-07, S-13, S-14, E-01, E-02, E-03, E-06, E-07, E-08, B-02, B-03
- **Spec-Refs**: rel/harness-rel#RULE-002, snapshot/harness-snapshot#RULE-snapshot-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, tests/agent_runtime/test_adjudication_policy_domain.py, tests/agent_runtime/test_adjudication_high_risk_fail_closed.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"policy_domain","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_runtime/test_adjudication_policy_domain.py","-q"],"timeout":240,"parallel":false},
  {"id":"high_risk_fail_closed","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_runtime/test_adjudication_high_risk_fail_closed.py","-q"],"timeout":240,"parallel":false}
]
```

### Description

`_adjudication_policy` 接入 resolver/域判定/effective_risk：MCP 缺审核官时，normal 仍 `return base`（未配置=不审），但 Run 已 high（或当前高危 skill 调用）不再 fail-open，改返回 `backend=None` 的 policy 按 `on_unavailable`（缺省 FAIL_CLOSED）处置。`run_service` 快照冻结写入域档位 + schema_version；动态 skill catalog 带 risk；同一 Run 每步命令走 RiskDomainResolver（前向 + 全局 OFF 总闸 + Run high 强制送审覆盖域 OFF）。chat review 转人工挂起；`intent_unknown` 按 chat 转人工/task 拒（IM 走 chat 语义的跨仓联调，准备 S-13）。

### Spec Delta

```json
[]
```

### Log
- [2026-12-14] created (draft)

---
- [2026-12-15T05:11:20.503Z] started tests=0e4ab1ec6fb0

### Verification

- 2026-12-15T05:22:26.912Z PASS commands=2/2 executed=2 deduped=0 elapsed=33305ms tests=0e4ab1ec6fb0 head=4089fce4b878 dirty=1
  - policy_domain PASS exit=0
  - high_risk_fail_closed PASS exit=0
## TASK-007: agent-worker 接线（送审路径 + 预扫 + 删除 TASKS_ENABLED）

- **Status**: done
- **Depends**: TASK-001, TASK-002, TASK-004, TASK-005
- **Source**: high-risk-skill-scoped-adjudication.backend.design.md#3.5.2, #3.5.5, #3.7.2, #3.7.3
- **Scenarios**: S-01, S-02, S-03, S-04, S-06, S-12, E-01, E-02, E-03, E-06, E-08, B-02, B-03
- **Spec-Refs**: rel/harness-rel#RULE-002
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/skill_command_adjudication.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/task_command_preflight.py, apps/agent-worker/src/muad_agent_worker/api/tasks.py, apps/agent-worker/src/muad_agent_worker/application/schedule_confirm.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/application/schedule_admission.py, packages/agent-core/src/muad_agent_core/adjudication/policy.py, tests/agent_core/adjudication/test_skill_command_risk_routing.py, tests/agent_core/adjudication/test_task_preflight_risk.py, tests/agent_core/adjudication/test_task_preflight.py, tests/agent_core/adjudication/test_task_channel_policy.py, tests/agent_core/adjudication/test_skill_command_adjudication.py, tests/agent_core/adjudication/test_skill_command_adjudicator_wiring.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"skill_command_risk_routing","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_skill_command_risk_routing.py","-q"],"timeout":240,"parallel":false},
  {"id":"task_preflight_risk","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_task_preflight_risk.py","-q"],"timeout":240,"parallel":false},
  {"id":"task_preflight_legacy","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_task_preflight.py","-q"],"timeout":180,"parallel":false},
  {"id":"skill_command_adjudication","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/adjudication/test_skill_command_adjudication.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

`SkillCommandAdjudicator` 与 `_build_task_adjudication` 改走单一 Resolver 与域档位/risk；**删除 `TASKS_ENABLED` kill-switch 读取**（`task_adjudication_enabled` 等），合并为 `MODE_TASK=OFF`（随快照冻结）。`_run_skill` 在送审 argv 前先 `raise_effective_risk(skill.risk_level)`（A1），送审时传 skill risk；review 在 task unattended 下直接拒不挂起。`scan_task_payload` 扩签名读 settings + skill risk，按"同档位 + 共享 heuristics 下限"预扫（ENFORCE 下 high/normal 都跑下限；命中拒建 `TASK_COMMAND_BLOCKED`；OFF 放行）；AGENTIC 建单 skill 未定按 normal/不预扫。子任务快照继承父 effective_risk，BATCH skill 风险抬升 Run。同步更新 `scan_task_payload` 调用点 `api/tasks.py`、`schedule_confirm.py`，并清理 worker 侧 `enabled` 读取点（`skill_command_adjudication.py`、`agentic/run.py`、`schedule_admission.py`）；既有测试 `test_task_preflight.py`、`test_skill_command_adjudication.py` 本地回归，`test_skill_command_adjudicator_wiring.py`、`test_task_channel_policy.py` 依赖 `resource`，Windows 不可收集，由 Linux CI/acceptance 覆盖。

### Spec Delta

```json
[]
```

### Log
- [2026-12-14] created (draft)

---
- [2026-12-15T05:22:40.053Z] started tests=123c073cc6d6
- [2026-12-15T06:05:52.845Z] reopen: 测试路径移至 agent_core 后重跑声明测试

### Verification

- 2026-12-15T06:04:36.932Z PASS commands=4/4 executed=4 deduped=0 elapsed=50303ms tests=123c073cc6d6 head=f585377bc192 dirty=1
  - skill_command_risk_routing PASS exit=0
  - task_preflight_risk PASS exit=0
  - task_preflight_legacy PASS exit=0
  - skill_command_adjudication PASS exit=0
- 2026-12-15T06:06:59.990Z PASS commands=4/4 executed=4 deduped=0 elapsed=64998ms tests=20958d6f376f head=f585377bc192 dirty=1 tests-changed
  - skill_command_risk_routing PASS exit=0
  - task_preflight_risk PASS exit=0
  - task_preflight_legacy PASS exit=0
  - skill_command_adjudication PASS exit=0
## TASK-008: 高危 skill 强制沙箱

- **Status**: done
- **Depends**: TASK-005, TASK-007
- **Source**: high-risk-skill-scoped-adjudication.backend.design.md#3.5.4
- **Scenarios**: S-11
- **Spec-Refs**: worker/harness-worker#RULE-015
- **Paths**: packages/agent-core/src/muad_agent_core/skill/sandboxed.py, packages/agent-core/src/muad_agent_core/skill/contracts.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, tests/agent_core/test_high_risk_sandbox.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"high_risk_sandbox","argv":[".venv/Scripts/python.exe","-m","pytest","tests/agent_core/test_high_risk_sandbox.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

高危 skill（risk_level=high）禁止 `dev-unsafe`/`disabled` 执行模式：在 `build_sandboxed_skill_executor` / `_run_skill` 的风险门禁处，若当前 skill risk=high 且 sandbox_mode 非 bwrap，直接失败（拒绝/`SandboxUnavailable`），不回落宿主；生产/非 Linux/无 bwrap 探针时高危 skill 直接失败。normal skill 沿用现有 `dev-unsafe`（仅 ENV=dev）行为。

### Spec Delta

```json
[]
```

### Log
- [2026-12-14] created (draft)

---
- [2026-12-15T06:07:17.419Z] started tests=c478d59586ba

### Verification

- 2026-12-15T06:27:27.403Z PASS commands=1/1 executed=1 deduped=0 elapsed=24058ms tests=96a2fb547b2b head=92f60c0683b8 dirty=1 tests-changed
  - high_risk_sandbox PASS exit=0
## TASK-009: Console 后端：导入/编辑风险标记 + 改标审计

- **Status**: done
- **Depends**: TASK-003, TASK-005
- **Source**: high-risk-skill-scoped-adjudication.backend.design.md#3.4.1, #3.4.5
- **Scenarios**: S-08, B-05
- **Spec-Refs**: rel/harness-rel#RULE-002, persistence/harness-data#RULE-009
- **Paths**: apps/console-platform/backend/src/muad_console_platform/api/skills.py, apps/console-platform/backend/src/muad_console_platform/application/dto.py, apps/console-platform/backend/src/muad_console_platform/application/skill_service.py, tests/console_skill/test_skill_risk_api.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"skill_risk_api","argv":[".venv/Scripts/python.exe","-m","pytest","tests/console_skill/test_skill_risk_api.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

`POST /skills/import`（multipart Form）增 `risk_level`（默认 normal，可选 high/normal）；`PUT /skills/{id}` 请求体增 `risk_level`（部分更新）。非法值返回 400。改标落审计（操作者/时间/前后值，沿用现有审计通道口径），并校验现有 skill 编辑权限。列表/详情响应带 `risk_level`（写入缺省 normal；读取缺失/非法按 fail-safe high 返回）。

### Spec Delta

```json
[]
```

### Log
- [2026-12-14] created (draft)

---
- [2026-12-15T06:28:13.105Z] started tests=aab94900a36e

### Verification

- 2026-12-15T06:37:10.135Z PASS commands=1/1 executed=1 deduped=0 elapsed=15985ms tests=aab94900a36e head=4142fd2fcac9 dirty=1
  - skill_risk_api PASS exit=0
## TASK-010: Console 前端：skill 风险标记 UI

- **Status**: done
- **Depends**: TASK-009
- **Source**: high-risk-skill-scoped-adjudication.frontend.design.md#3.3, #3.4, #3.5
- **Scenarios**: S-08
- **Spec-Refs**: rel/harness-rel#RULE-002
- **Paths**: apps/console-platform/frontend/src/modules/skill-management/SkillImportModal.tsx, apps/console-platform/frontend/src/modules/skill-management/SkillPage.tsx, apps/console-platform/frontend/src/modules/skill-management/SkillDetailSideSheet.tsx, apps/console-platform/frontend/src/modules/skill-management/RiskBadge.tsx, apps/console-platform/frontend/src/modules/skill-management/RiskEditAction.tsx, apps/console-platform/frontend/src/modules/skill-management/services/skills.ts, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/frontend/test_skill_risk_ui_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"skill_risk_ui_contract","argv":[".venv/Scripts/python.exe","-m","pytest","tests/frontend/test_skill_risk_ui_contract.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

`SkillImportModal` 增风险等级 Select（默认 normal，可选 high/normal），随表单提交 `risk_level`；`SkillPage` 列表新增风险列（`RiskBadge`：high 红/normal 中性）；`SkillDetailSideSheet` 展示 risk；提供改标入口（复用 `updateSkill` 扩展类型），成功提示"下次执行生效"，加载/空/错/成功四态齐备；中英文 i18n 文案补齐；旧响应缺字段时按 normal 展示。

### Spec Delta

```json
[]
```

### Log
- [2026-12-14] created (draft)

---
- [2026-12-15T06:37:40.944Z] started tests=cb71192df18c

### Verification

- 2026-12-15T06:45:47.124Z PASS commands=1/1 executed=1 deduped=0 elapsed=21263ms tests=cb71192df18c head=d44485dac58e dirty=1
  - skill_risk_ui_contract PASS exit=0
## TASK-011: 可观测收尾与 CI 门禁

- **Status**: done
- **Depends**: TASK-002, TASK-006, TASK-007
- **Source**: high-risk-skill-scoped-adjudication.backend.design.md#3.6.3, #3.7.5, #3.7.6
- **Scenarios**: S-09, S-10, E-03
- **Spec-Refs**: rel/harness-rel#RULE-002
- **Paths**: apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/agent-worker/src/muad_agent_worker/infrastructure/tool_call_audit.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, apps/agent-runtime/src/muad_agent_runtime/application/adjudication/__init__.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/audit_writer.py, packages/agent-core/src/muad_agent_core/adjudication/audit.py, packages/agent-core/src/muad_agent_core/adjudication/policy.py, tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py, tests/architecture/test_capacity_webchat_worker_console_metrics.py, docs/configuration-inventory.csv, docs/operations/adjudication-backend-integration.md, tests/test_configuration_inventory.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"configuration_inventory","argv":[".venv/Scripts/python.exe","-m","pytest","tests/test_configuration_inventory.py","-q"],"timeout":180,"parallel":false},
  {"id":"metrics_labels","argv":[".venv/Scripts/python.exe","-m","pytest","tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py","-q"],"timeout":180,"parallel":false}
]
```

### Description

worker 启动装配处 `install_recorder(...)` 接入指标（消除任务通道 no-op 缺口）；`adjudication_decisions_total{risk_level,decision,skip_reason}` 加入 `metrics.py` 注册与架构测试标签 allowlist；删除/替换旧 `adjudication_unreviewed_total` 注册点；用 `scripts/regen_config_inventory.py` 重生成 `docs/configuration-inventory.csv`（新增 env 盘点）；更新 `docs/operations/adjudication-backend-integration.md`（新 env/域档位/删除 `ENABLED` 与 `TASKS_ENABLED` 的说明）。

### Spec Delta

```json
[]
```

### Log
- [2026-12-14] created (draft)
- [2026-12-15T06:46:19.016Z] started tests=b422649ee73b

### Verification

- 2026-12-15T07:14:26.263Z PASS commands=2/2 executed=2 deduped=0 elapsed=66145ms tests=b422649ee73b head=4c9197c2747a dirty=1
  - configuration_inventory PASS exit=0
  - metrics_labels PASS exit=0
