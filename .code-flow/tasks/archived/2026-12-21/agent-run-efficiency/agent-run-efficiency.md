---
{"version":1,"requirement":"agent-run-efficiency"}
---
# Tasks: agent-run-efficiency

依据同目录 PRD v0.11、backend design v1.5 与人工验收场景 `agent-run-efficiency.scenarios.md`。实现遵循 CLAUDE.md、相关 Spec 与项目约定；不新增表/迁移/配置/连接池，不做兼容层/双写。**v1.5 产品决策：保留现有同用户同 Agent 共享 `<agent_root>/data`（跨 Agent 仍隔离），撤销 PRIVATE_ROOT/按 skill_key 隔离/双目录扫描/历史迁移/排空发布；只保留草稿目录保护、JS 离线隔离与 outputs/deliverables 隔离；不改变现有用户数据 TTL/生命周期（长期数据/跨 Agent/草稿读正式数据/共享密钥边界后续单独评估）。** 性能防退化与既有能力防回归均纳入验收：NFR-PERF-08~10 与 NFR-REG-01（B-06/B-07～B-16；同环境 P95 退化 >5% 初步预警线，最终门槛按基线波动确认），未实测前不宣称性能结论。

实施顺序：
- 第一批 P0 执行效率（FEAT-01/03/平台侧）：TASK-001～TASK-005；共享底层变更覆盖所有调用方回归，第一批单独验收。
- 第二批 P0 工作区共享保护与输出可靠性（FEAT-04/07）：TASK-006～TASK-008（TASK-008 依赖 TASK-007）；共享数据/草稿保护与输出登记独立验收。
- 第三批 P1 业务 Skill 性能（FEAT-02 与 FEAT-03 Skill 脚本）：因 Q-03 尚未获取 `incident-auto-response` 源码，按 design 的 deferred 约定不列入本需求可执行 TASK；由独立 Skill 需求承接 S-10/B-04，平台侧不等它。
- 第四批 P1 业务密钥策略（FEAT-05）：TASK-009→TASK-010；明确共享数据中业务密钥可见边界但不新增平台拦截。
- 人工回归：B-06 性能基线、B-07～B-16 既有能力防回归按对应 TASK 的 Verification/Checklist 执行并留档；B-05 为共享数据发布/回滚无迁移检查。

## TASK-001: fit_history working 优先与降级占位文案（FEAT-01）

- **Status**: done
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-01、3.6–3.7、INV-02、RISK-01、NFR-REG-01
- **Scenarios**: S-02, E-03, B-03, B-06, B-07, B-08
- **Spec-Refs**: snapshot/harness-snapshot, artifact/harness-skill, test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/context/**, tests/agent_core/test_context_compactor.py, tests/agent_runtime/test_context_builder_retention.py, tests/agent_runtime/test_context_compaction_artifacts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_core/test_context_compactor.py",
      "tests/agent_runtime/test_context_builder_retention.py",
      "tests/agent_runtime/test_context_compaction_artifacts.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

把 `fit_history` 的预算填充顺序改为先 `working`（当前 Run）后 `older`（历史），在既有 budget/pinned/prefix/head/最新完整轮保护后分配预算；改写 `_omitted_result_text` 降级占位，使其不再直接诱导按原参数重读，而是提示按可用分页/原文引用续读。保留既有压缩失败退原历史、降级可见与审计语义。

- **Invariants / Failure cases**: 不变量 INV-02：预算不变、保护集合不变、仍不足才 degraded/drop 且可见记录；重复读因果未证实，验收同时看工作集保留率/重复读率/Token 完成率，固定轨迹/序列回放只验证结构不宣称调用次数下降；**保留共享数据后，共享文件被其他 Skill 修改后的再次读取是有效读取，不得计入无效重复**；无新表/配置/runner seam；压缩耗时不明显退化；普通短对话/跨轮业务约束/历史附件不回归（NFR-REG-01/B-07/B-08）。
- **Verification**: 合成用例对比 older-heavy 与 working-heavy 预算分配、保护集合和降级 outcome；共享文件版本变化后的重读不计无效重复；场景 S-02/E-03/B-03/B-07/B-08；性能回归记录见 B-06；现有压缩/摘要/回滚测试不得回归。
- **Non-goals / Compatibility**: 不实现 RunReadLedger 可见性短路；不调整 history_budget_tokens/persist_threshold_bytes；不改摘要协议或外置失败整轮回滚；不加入模型行为调用次数硬断言；不改变共享数据/草稿/JS 隔离。

### Checklist

- [x] working 优先填充与既有保护集合/降级语义测试通过
- [x] 占位文案改写并覆盖需细节时的续读指引
- [x] 共享文件修改后重读有效回归与跨轮业务约束/附件场景已覆盖
- [x] 补跑长会话压缩耗时/内存对比并记录 B-06 基线

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created
- [2026-12-21T18:11:02.892Z] started tests=d034f2401196

### Verification

- 尚未执行
- 2026-12-21T18:12:15.018Z PASS commands=1/1 executed=1 deduped=0 elapsed=4551ms tests=d034f2401196 head=293880e61441 dirty=1
  - regression PASS exit=0
## TASK-002: skill_draft read 分页与 reference_payload 续读提示（FEAT-01）

- **Status**: done
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-02、3.6、S-03/E-04/B-01
- **Scenarios**: S-03, E-04, B-01
- **Spec-Refs**: artifact/harness-skill, api/harness-api, snapshot/harness-snapshot, test/harness-test
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/skill_resources.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_draft_client.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tool_results.py, apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py, apps/console-platform/backend/src/muad_console_platform/application/skill_draft_service.py, apps/console-platform/backend/src/muad_console_platform/api/internal_skill_drafts.py, tests/agent_core/test_skill_context_window.py, tests/agent_runtime/test_draft_tools.py, tests/agent_runtime/test_artifact_results.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_core/test_skill_context_window.py",
      "tests/agent_runtime/test_draft_tools.py",
      "tests/agent_runtime/test_artifact_results.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在 `muad_skill_sdk.skill_resources` 抽取纯文本行分页 helper（现有 `line_page` 复用），`skill_draft read` schema 增加 `offset_line`/`limit_lines` 并返回 `content`/`next_offset_line`/`truncated`/`total_lines`/`revision`；Console `SkillDraftService.read` additive 返回 revision；`reference_payload` 保持四键 artifact 并增加确定性 `read_hint`，写入与重建共用。

- **Invariants / Failure cases**: 二进制/目录保持原结构；越界 `offset_line` 空页且 `truncated=false`，仅非法类型/范围报参数错误；不落临时文件；artifact 四键不二次截断；schema `additionalProperties:false` 必须补字段；不新增外部 API；草稿数据保持原位隔离，不影响共享正式数据。
- **Verification**: 测试覆盖分页拼全、超长行、越界空页、二进制/目录、非法参数、Console read revision、外置引用 read_hint 确定性；S-03/E-04/B-01；检查分页后模型输入字节/Token 下降且不引入文件读取回归。
- **Non-goals / Compatibility**: 不改前端界面；不改变 `read_skill_resource` 既有分页语义与资源上限；不引入新存储或缓存；不改共享工作区数据路径。

### Checklist

- [x] 纯文本分页 helper 复用并覆盖边界语义
- [x] draft read schema/response 与 Console revision 同步
- [x] reference_payload 写入/重建同源并有确定性测试

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "artifact/harness-skill",
    "ref": "RULE-015",
    "before": "Skill 内容读取必须有界：SKILL.md 有硬上限与告警线；load_skill 返回有界资源索引；read_skill_resource 按行分页；search_skill_resource 只做字面量搜索；二进制资源不得按文本读取。",
    "rule": "Skill 内容读取必须有界：SKILL.md 有硬上限与告警线；load_skill 返回有界资源索引；read_skill_resource 与 `skill_draft read` 文本文件按行分页（共用 `muad_skill_sdk.skill_resources` 行分页语义，越界 `offset_line` 返回空页且 `truncated=false`）；search_skill_resource 只做字面量搜索；二进制资源不得按文本读取；外置工具结果 `reference_payload` 保持 artifact 四键并附确定性的 `read_attachment(artifact_id, offset, limit)` 续读提示（写入侧与重建侧共用同一实现）。",
    "evidence": "agent-run-efficiency.backend.design.md §3.2 D-02、§3.6；S-03/E-04/B-01"
  }
]
```

### Log

- [2026-12-22] created
- [2026-12-21T18:12:21.967Z] started tests=59cf3b4b1488

### Verification

- 尚未执行
- 2026-12-21T18:14:41.640Z PASS commands=1/1 executed=1 deduped=0 elapsed=4260ms tests=59cf3b4b1488 head=293880e61441 dirty=1
  - regression PASS exit=0
## TASK-003: Review 无进展 latest/best 状态与检查点恢复（FEAT-01）

- **Status**: done
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-09、3.4、3.6–3.7、INV、P-45/P-57
- **Scenarios**: S-04, B-14
- **Spec-Refs**: snapshot/harness-snapshot, test/harness-test
- **Paths**: packages/contracts/src/muad_contracts/tool_events.py, packages/agent-core/src/muad_agent_core/agent/failure.py, packages/agent-core/src/muad_agent_core/agent/termination.py, packages/agent-core/src/muad_agent_core/agent/recovery.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/tools/outcome.py, packages/agent-core/src/muad_agent_core/skill/result_profiles.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, tests/agent_core/test_failure_state.py, tests/agent_core/test_review_progress_state.py, tests/agent_runtime/test_skill_tools.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_core/test_failure_state.py",
      "tests/agent_core/test_review_progress_state.py",
      "tests/agent_runtime/test_skill_tools.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

扩展 review 进展事实：`FailureState` 按 draft 区分最近一次检查结果 `last=(revision, errors, warnings, findings 摘要)` 与历史最佳进展 `best=(revision, errors)`，随既有检查点 payload 持久化（无 DB 迁移）；`ReviewSignal.review_progress` 从 outcome/恢复链路携带摘要。errors=0 清理；同一 Run 内同 draft+同 revision+同摘要且 errors>0 的自动重复 review 第二次直接特判 NO_PROGRESS（冻结 trigger/source，不依赖 `_count_failure` 阈值）；用户新消息/新 Run/明确要求复查重新获得一次检查；非相同结果仅 revision 更新且 errors 严格低于 best 时重置计数并更新 best，否则更新 last 按既有阈值计数。

- **Invariants / Failure cases**: 复现表：rev6/errors3 基线继续 → rev7/errors3/findings 变化允许继续 → 同 Run rev7/errors3/相同停止；检查点恢复后第三次仍停止；用户新消息/新 Run/明确要求复核不被旧 Run 自动停止状态误伤；errors=0 成功不被误伤；既有 pending output failure 不被 review 清除；保持 `snapshot#RULE-003/005` 失败状态机语义；不写新事件/表。
- **Verification**: 单测覆盖 second-identical 特判、非改善新 revision 不重置、严格改善重置、errors=0 清理、检查点 to_payload/from_payload 恢复及恢复后再 review、新 Run/不同摘要不早停；S-04/B-14；与现有 `test_failure_state.py` 全量兼容。
- **Non-goals / Compatibility**: 不改 `self-skill-review` 检查规则/输出格式（由 TASK-010 同步策略）；不新增数据库列或迁移；不改变其他失败类型阈值；不修改共享数据目录。

### Checklist

- [x] ReviewSignal/FailureState 最新与最佳状态及持久化完成
- [x] 第二次相同直接停止、用户新 Run/明确复核放行与检查点恢复测试通过
- [x] 确认 pending output 与 errors=0 既有行为不回归

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created
- [2026-12-21T18:14:45.424Z] started tests=f578ca1965b5

### Verification

- 尚未执行
- 2026-12-21T18:17:18.829Z PASS commands=1/1 executed=1 deduped=0 elapsed=5198ms tests=f578ca1965b5 head=293880e61441 dirty=1
  - regression PASS exit=0
## TASK-004: 取消/中断/异步在途/迟到结果的合成事实与保证边界（FEAT-03 平台侧）

- **Status**: done
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-10、3.6 ContextBuilder、3.7、INV-08、NFR-REL-01、P-56
- **Scenarios**: S-12, E-05, B-13
- **Spec-Refs**: snapshot/harness-snapshot, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py, apps/agent-runtime/src/muad_agent_runtime/application/finalization/**, apps/im-gateway/src/muad_im_gateway/application/stream_renderer.py, tests/agent_runtime/test_context_builder_retention.py, tests/agent_runtime/test_context_builder_cancel_fact.py, tests/agent_runtime/test_cancel_hint.py, tests/agent_runtime/test_stream_cancel_midway.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_runtime/test_context_builder_retention.py",
      "tests/agent_runtime/test_context_builder_cancel_fact.py",
      "tests/agent_runtime/test_cancel_hint.py",
      "tests/agent_runtime/test_stream_cancel_midway.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在 `context_builder` 历史重建时为无配对 TOOL 结果的未完成 assistant tool_calls 生成合成 TOOL 消息，但仅在存在后续确认 `CANCEL`/执行中断事实时生成：按事实区分用户取消与执行中断，内容明确结果未知（不写成成功/失败）、用户已停止且未再次明确要求不得自动恢复全量执行；保持 assistant tool_calls 与 TOOL 成对。明确状态矩阵：用户明确取消→不自动恢复；进程异常中断→结果未知；后台工具仍在执行→保留等待/续接；结果延迟到达→接收真实结果；用户明确要求继续→正常执行。保留既有取消回执展示并核对不自动重新调度。

- **Invariants / Failure cases**: 保持 `snapshot#RULE-003/005/008` 未知语义；仅依据 CANCEL/确认中断事实，不凭缺少 TOOL_CALL 结果判取消；不伪造 CANCEL；不改变已完成调用配对；合成消息只是模型可见提示，不构成外部幂等保证；平台不因历史恢复自动重新调度已取消执行，未确认副作用保持未知，外部写入幂等归 Skill；不新增事件写入。
- **Verification**: 单测覆盖用户 CANCEL、无 CANCEL 中断、后台异步仍在执行、结果延迟到达、用户明确继续、无结果工具调用配对、已完成调用不变、取消回执/终态渲染回归；S-12/E-05/B-13 人工确认状态区分与不自动重启；不把模型行为写成 100% 机检。
- **Non-goals / Compatibility**: 不改 `incident-auto-response` 的 `SKILL.md`/脚本（Q-03 deferred）；不引入平台外部写入幂等锁；不新增细粒度进度框架；不改变共享数据访问/取消回执既有契约。

### Checklist

- [x] 合成 TOOL 事实仅覆盖取消与确认中断两类来源，不误伤异步在途/迟到结果
- [x] 验证 tool_calls/TOOL 成对且不写成成功/失败
- [x] 取消回执/终态与 NFR-REL-01 边界回归通过

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created
- [2026-12-21T18:17:22.494Z] started tests=35cbf53d6f4b

### Verification

- 尚未执行
- 2026-12-21T18:19:45.595Z PASS commands=1/1 executed=1 deduped=0 elapsed=14856ms tests=35cbf53d6f4b head=293880e61441 dirty=1
  - regression PASS exit=0
## TASK-005: 导出脱敏与压缩统计双口径修复（FEAT-01/06 可观测）

- **Status**: done
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-08、3.7 可观测、S-07/B-03
- **Scenarios**: S-07, B-03
- **Spec-Refs**: logging/harness-log, snapshot/harness-snapshot, secret/harness-secret, test/harness-test
- **Paths**: packages/logging-kit/src/muad_logging/redaction.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_service.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_render.py, apps/agent-runtime/src/muad_agent_runtime/application/context_events.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tool_results.py, tests/console_platform/test_execution_export_render.py, tests/console_platform/test_execution_export_business_fields.py, tests/console_platform/test_execution_export_e02.py, tests/console_platform/test_execution_export_e03.py, tests/console_platform/test_execution_export_contract.py, tests/agent_runtime/test_context_compaction_artifacts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/console_platform/test_execution_export_render.py",
      "tests/console_platform/test_execution_export_business_fields.py",
      "tests/console_platform/test_execution_export_e02.py",
      "tests/console_platform/test_execution_export_e03.py",
      "tests/console_platform/test_execution_export_contract.py",
      "tests/agent_runtime/test_context_compaction_artifacts.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

修复导出脱敏误伤：让 `history_budget_tokens` 可核验（不再显示 `***`）；导出统计区分 dropped/degraded occurrences/unique/summary，事件 payload additive `degraded_call_ids`；保留 `partial` 有意命名并补测试说明；基线 outcome 63 succeeded/8 cancelled/5 failed 作为验证样本。

- **Invariants / Failure cases**: 平台 Owner 凭据/全局日志/事件/导出 redaction 不得放宽；新增字段 additive、旧导出字段保持；不新增表/事件写库；`partial` 不改名；JSON/Markdown 两侧统计口径一致；不把重复 degraded 事件当唯一重读；不把共享文件版本变化的合理重读计为无效重复。
- **Verification**: 导出渲染/契约/业务字段测试覆盖冻结预算可见、双口径、additive payload、partial 命名保留、canary 不变；S-07/B-03；核对导出结果基线与本轮统计。
- **Non-goals / Compatibility**: 不增监控表/新事件流；不改平台设置/压缩配置；不做前端导出页大改；不改共享数据/草稿路径。

### Checklist

- [x] history_budget_tokens 在 JSON/Markdown 导出可核验
- [x] occurrences 与 unique/summary 双口径及 degraded_call_ids 测试通过
- [x] partial 有意命名与平台 redaction canary 回归通过

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created
- [2026-12-21T18:20:33.994Z] started tests=4582b156942d

### Verification

- 尚未执行
- 2026-12-21T18:23:41.776Z PASS commands=1/1 executed=1 deduped=0 elapsed=22915ms tests=4582b156942d head=51e32720f0e0 dirty=1
  - regression PASS exit=0
## TASK-006: 共享工作区保留、草稿目录保护与共享文件管理规范（FEAT-04）

- **Status**: done
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-03/D-04/D-14、3.4、3.5–3.7、INV-01/05/11、P-52/P-53/P-54/P-55
- **Scenarios**: S-05, S-06, S-13, E-06, B-02, B-05, B-06, B-09, B-10, B-11, B-14, B-15
- **Spec-Refs**: artifact/harness-skill, snapshot/harness-snapshot, test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/workspace.py, packages/agent-core/src/muad_agent_core/sandbox/workspace_shell.py, packages/agent-core/src/muad_agent_core/sandbox/bwrap.py, packages/agent-core/src/muad_agent_core/skill/sandboxed.py, packages/agent-core/src/muad_agent_core/skill/draft_shell.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_tools.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, skills/self-skill-creator/**, docs/operations/sandbox-solution.md, docs/operations/legacy-skill-migration.md, tests/contracts/test_skill_sandbox_contracts.py, tests/agent_core/test_sandboxed_skill_executor.py, tests/agent_core/test_skill_output_path.py, tests/agent_core/test_shared_workspace_data.py, tests/agent_runtime/test_workspace_file_tool.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/agent_worker/test_workspace_assembly.py, tests/skills/test_self_skill_creator_guidance.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/contracts/test_skill_sandbox_contracts.py",
      "tests/agent_core/test_sandboxed_skill_executor.py",
      "tests/agent_core/test_skill_output_path.py",
      "tests/agent_core/test_shared_workspace_data.py",
      "tests/agent_runtime/test_workspace_file_tool.py",
      "tests/agent_runtime/test_workspace_shell_tool.py",
      "tests/agent_worker/test_workspace_assembly.py",
      "tests/skills/test_self_skill_creator_guidance.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

保留现有同 Agent 共享 `<agent_root>/data` 能力（同用户同 Agent 所有正式 Python Skill/会话/定时任务共享，跨 Agent 隔离），不创建 PRIVATE_ROOT/`.muad`、不按 `skill_key` 切分、不迁移/不删除历史数据、不改 `SkillExecutionRequest`/Worker 传参契约。实现草稿目录保护：`skill-drafts/`、`draft-tests/<draft_id>/data`、`.draft-activity` 原位保留；workspace shell/正式 Python Skill 经 bwrap 空挂载/tmpfs 隐藏草稿目录（共享 `data/` 保持可见）；宿主共享 `resolve_workspace_path/resolve_workspace_file` 拒绝草稿前缀及 canonical symlink 目标；JS/offline 保持 temp isolated/断网/无 platform/egress、不挂共享数据（RULE-020）；outputs/deliverables 隔离不变。更新 self-skill-creator 指引与 docs：业务数据可跨 Skill 共享，Skill 自身缓存/临时状态建议独立子目录，同目录临时文件+`os.replace` 原子写，并发读改写按需版本检查/互斥；记录共享业务密钥可见边界与长期 TTL/跨 Agent/草稿读正式数据的后续评估。

- **Invariants / Failure cases**: 不变量 INV-01/05/11：同 Agent 共享 `data/` 可用，跨 Agent 隔离；草稿目录对 workspace/正式 Skill/宿主不可见或拒绝（含 symlink），但不得误拒绝共享 `data/`；JS 不挂共享数据；不迁移/不删除/不清空共享数据或草稿；TTL/配额保持现有单树逻辑（不新增双目录/每 Skill 扫描）；共享业务密钥允许上传但不拦截，写共享 `data/` 时同 Agent 正式 Skill 可读（开发规范说明独立子目录/共享范围）；平台 Owner 凭据不得入共享目录；共享文件修改后的重读有效；无 PRIVATE_ROOT/无排空发布/无迁移，回滚仅回退镜像。
- **Verification**: 契约/单测断言共享 data 在 formal Skill/workspace/宿主可读写、草稿目录隐藏/拒绝（含 symlink/点路径/cwd）、JS 无共享数据挂载、Worker/Runtime 路径一致、无 `.muad`；S-05/S-06/S-13/E-06/B-02/B-05；真实 bwrap/JS 场景按 scenarios 人工记录；B-09/B-10/B-11/B-14/B-15 回归；B-06 同 Agent 40 Skill 共享数据大目录扫描基线由既有单树逻辑完成；不新增表/配置/查询。
- **Non-goals / Compatibility**: 不按 skill_key 隔离数据目录；不创建 PRIVATE_ROOT/不迁移/不排空；不修改现有用户数据 TTL/生命周期；不改造跨 Agent 用户级共享；不实现草稿读正式数据授权/快照；不改 outputs/deliverables 物理根；不新增共享数据分布式锁；不改 Skill 包 invocation/results 契约；不实现 FEAT-02/03 Skill 脚本（deferred）。

### Checklist

- [x] 共享 data 保持现有路径与多 Skill/会话/定时任务业务流回归通过
- [x] 草稿目录隐藏、宿主解析拒绝与 JS 隔离契约/真实沙箱验证通过
- [x] self-skill-creator 指引与 docs 共享数据文件命名/原子写/并发/密钥边界同步
- [x] 无 PRIVATE_ROOT/无迁移/无 TTL 变更检查及 B-09～B-11/B-14/B-15 回归记录

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "artifact/harness-skill",
    "rule": "正式 Python Skill 保留现有 `<tenant>/<user>/<agent>/data` 共享（同 Agent 所有正式 Skill、会话与定时任务共享，跨 Agent 隔离）；草稿 `draft-tests/<draft_id>/data`、`skill-drafts/`、`.draft-activity` 原位隔离；workspace shell、正式 Python Skill 与宿主工具不得暴露 `skill-drafts`/`draft-tests`（拒绝前缀及 canonical symlink 解析目标），同时共享 `data/` 保持可访问；正式 JavaScript/offline 入口保持断网隔离且不挂共享工作区数据（RULE-020）；共享业务数据可跨 Skill 读写，Skill 自身缓存/临时状态建议独立子目录，文件完整写用同目录临时文件+`os.replace`，并发读改写按需版本检查/互斥，平台不按 Skill 限制目录/不加分布式锁；`outputs/` 与 `deliverables/` 按执行隔离不变。",
    "evidence": "agent-run-efficiency.backend.design.md §3.2 D-03/D-04/D-14、§3.5、INV-01/05/11；S-05/S-06/S-13/E-06/B-02/B-09/B-10/B-11/B-14/B-15"
  }
]
```

### Log

- [2026-12-22] created
- [2026-12-21T18:23:51.410Z] started tests=27b36a467ff2

### Verification

- 尚未执行
- 2026-12-21T18:27:48.173Z PASS commands=1/1 executed=1 deduped=0 elapsed=11451ms tests=27b36a467ff2 head=9a59d4a92ce6 dirty=1
  - regression PASS exit=0
## TASK-007: 输出收尾登记流式化、单连接锁与提交不确定安全（FEAT-07）

- **Status**: done
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-05、3.6、3.7、INV-03/04/06/10/11、P-40/P-43/P-49/P-55
- **Scenarios**: S-01, S-09, S-11, E-01, E-02, B-06, B-12, B-15, B-16
- **Spec-Refs**: artifact/harness-skill, snapshot/harness-snapshot, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/final_media.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, packages/artifact-store/src/muad_artifact_store/nfs.py, packages/artifact-store/src/muad_artifact_store/immutable.py, tests/agent_runtime/test_artifact_output_registration.py, tests/agent_runtime/test_output_artifacts.py, tests/agent_runtime/test_artifact_results.py, tests/test_artifact_store_immutable.py, tests/agent_runtime/test_output_registration_performance.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_runtime/test_artifact_output_registration.py",
      "tests/agent_runtime/test_output_artifacts.py",
      "tests/agent_runtime/test_artifact_results.py",
      "tests/test_artifact_store_immutable.py",
      "tests/agent_runtime/test_output_registration_performance.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

改造 `OutputArtifactWriter`/`SkillOutputArtifactRegistrar`：入口预查重命中直接返回（零读/不加锁/不写事务）；未命中 `open_file_no_follow` + `to_thread stage_stream` 流式校验一次 SHA-256，行复用 checksum/size（无整文件 bytes、无第三次哈希）；仅 `stage_stream` 完成且校验通过后，在同一物理数据库连接上取得 `(tenant_id, storage_key)` PostgreSQL session advisory lock、执行 `publish_staged` 唯一 storage_key（文件先于行）、短事务查重+`ON CONFLICT` 插入/提交并 `finally pg_advisory_unlock`（异常丢弃连接），禁止同时占两条连接；提交不确定时保持锁下有限次幂等重试/按 id 核实、仍未确定保留文件+孤儿告警，禁止按新事务查不到删除最终文件；确定未提交/冲突 loser 只清理自己的 key/staged；`FinalMediaRegistrar.apply` resolve 进 `to_thread`；`save(bytes)`/`append_artifact` 移出事件循环并统一走共享 outbound 发布协议。

- **Invariants / Failure cases**: 不变量 INV-03/04/06/10/11：不可变 `os.link` 语义不变；checksum/size 一致才发布；不持 PG 行事务跨文件复制；同 key 并发 loser 不碰赢家；提交不确定不产生有行无文件；锁/连接不泄漏（测试后 advisory locks 归零）；小文件锁开销只发生在 stage 校验后；重复登记已有 checksum 的 `OutputFile` 零读（路径交付仍先算 checksum）；**共享底层组件全部调用方契约保持**：Skill 输出、图片/附件交付、ZIP 归档、Skill 包导出、执行记录导出、`append_artifact` 新版本；同名不同内容/追加版本不误去重，下载/IM 发送/历史版本读取一致。
- **Verification**: 现有登记/输出/不可变性测试迁移并补故障注入：COMMIT 在飞后成功、发布后落行前崩溃、并发 loser、取消、预查重命中零读/无锁；新增性能测试对比 100 小文件 P50/P95、16MiB 峰值内存/事件循环不阻塞、高并发无连接池耗尽/锁泄漏；共享调用方回归覆盖 B-12（图片/附件/ZIP/导出/IM）、B-15（卡片 Skill 真实业务）、B-16（高并发连接池/维护任务）；S-01/S-09/S-11/E-01/E-02/B-06。
- **Non-goals / Compatibility**: 不新增表/配置/第二套不可变发布原语；不统一 outputs/deliverables；不实现最终孤儿扫描（TASK-008）；不改变交付/下载契约；不改共享数据目录路径。

### Checklist

- [x] 单连接预查重/stage/锁/短事务/unlock 流程与失败清理完成
- [x] 提交不确定/崩溃/并发/取消故障注入通过
- [x] save/append/FinalMedia off-loop 与统一协议完成
- [x] 共享 OutputArtifactWriter 全调用方（图片/附件/ZIP/导出/追加/IM/历史版本）回归通过
- [x] 100 小文件/16MiB/高并发性能测试记录留档

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created
- [2026-12-21T18:27:56.598Z] started tests=56b854b97356

### Verification

- 尚未执行
- 2026-12-21T18:43:42.385Z PASS commands=1/1 executed=1 deduped=0 elapsed=22164ms tests=56b854b97356 head=47a2194fe822 dirty=1
  - regression PASS exit=0
## TASK-008: 有界 leader-only 最终孤儿清理（FEAT-07）

- **Status**: done
- **Depends**: TASK-007
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-05/D-13、3.6 cleanup_orphan_outputs、3.7、INV-09/10/11、P-43/P-48
- **Scenarios**: E-01, E-02, S-11, B-06, B-16
- **Spec-Refs**: artifact/harness-skill, test/harness-test, worker/harness-worker
- **Paths**: packages/artifact-store/src/muad_artifact_store/nfs.py, apps/agent-runtime/src/muad_agent_runtime/main.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/**, tests/test_artifact_store_immutable.py, tests/agent_runtime/test_orphan_output_cleanup.py, tests/agent_runtime/test_artifact_output_registration.py, tests/agent_runtime/test_workspace_maintenance.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/test_artifact_store_immutable.py",
      "tests/agent_runtime/test_orphan_output_cleanup.py",
      "tests/agent_runtime/test_artifact_output_registration.py",
      "tests/agent_runtime/test_workspace_maintenance.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

新增最终孤儿清理 `cleanup_orphan_outputs`：独立低频率 leader-only 维护节拍（复用现有 `LeaderElector`/`leader_lease` 互斥，不挂高频维护循环/每 Run 路径），流式 `os.scandir` 按确定性 key 前缀分片轮转 + leader 内存游标；单轮最多 `ORPHAN_SCAN_MAX_FILES` 个文件与 `ORPHAN_SCAN_MAX_ENTRIES` 个目录条目且受 `ORPHAN_SCAN_TIME_BUDGET_SEC` 时间预算，单轮游标最多完成一次逻辑遍历，扫描在 `to_thread` 执行，达限立即让出；每批收集 `ORPHAN_DB_BATCH_SIZE` 个候选 storage_key 用一次 `WHERE storage_key IN (...)` 批量查询 Artifact 行（禁止逐文件查询）；仅对批量无行的疑似孤儿逐个 `pg_try_advisory_lock` 同 `(tenant_id, storage_key)` + 持锁全新事务二次核实无行后删除，finally unlock/异常丢弃连接；锁忙、DB 查询失败或提交状态无法确认跳过本轮/候选并告警；每轮最多一条连接，拿不到连接/池压力高跳过或退避；覆盖 register/save(bytes)/append_artifact 全部 outbound 写入方。

- **Invariants / Failure cases**: 不变量 INV-09/10/11：单轮工作量严格有界；单副本 leader；批量查询禁止逐文件 DB；只对疑似孤儿加锁二次核实；不删有行文件、不扫 `.staging`/`skills/**`；DB 失败/提交状态不明不删；不新增表/配置/连接池；清理与 COMMIT 在飞并发安全（宽限期不替代锁协调）；高并发下不挤占普通 Run/业务连接池（B-16）。
- **Verification**: 测试覆盖：批量查询次数/单轮预算与游标推进、leader 互斥（多副本仅一个执行）、锁忙跳过、DB 失败跳过、未提交 COMMIT 并发不误删、发布后落行前崩溃真实孤儿超宽限期清理、有行保留、三类 writer 覆盖；S-11/E-02/B-06/B-16 大规模产物清理与高并发回归；查询/连接/advisory locks 归零断言。
- **Non-goals / Compatibility**: 不新增数据库表/清理状态表/配置；不改 `cleanup_staged` 既有 `.staging` 语义；不清理 `skills/**`/exports/tools 既有规则；不实现新缓存层；不改共享数据目录。

### Checklist

- [x] 独立 leader-only 低频维护循环与分片/预算/游标实现
- [x] 批量 Artifact 查询与仅疑似孤儿锁+二次核实完成
- [x] 大规模 backlog/并发/DB 失败/真实孤儿/有行保留测试通过
- [x] 高并发与普通 Run/连接池互不挤占回归并更新 harness-skill RULE-002 清理范围 Delta

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "artifact/harness-skill",
    "ref": "RULE-002",
    "before": "非 Skill 产物必须使用 `skills/` 之外的前缀（导出用 `exports/{tenant}/{export_id}/...`，工具大结果用 `tools/{tenant}/{run_id}/{artifact_id}/result.bin`）；孤儿清理只扫 `skills/**`，禁止复用该前缀。",
    "rule": "非 Skill 产物必须使用 `skills/` 之外的前缀（导出用 `exports/{tenant}/{export_id}/...`，工具大结果用 `tools/{tenant}/{run_id}/{artifact_id}/result.bin`，Skill 输出登记使用 `outbound/`）；孤儿清理只扫 `skills/**` 与 `outbound/**`，禁止复用 `skills/` 前缀；`outbound/**` 清理只在独立低频率 leader-only 维护节拍中单轮有界扫描（文件数/时间预算与游标），批量查询 Artifact 行（禁止逐文件查询），仅对疑似孤儿按 `(tenant_id, storage_key)` 持 advisory lock 并二次核实无行后删除；锁忙、数据库查询失败或提交状态无法确认时跳过，不得删除在途登记文件，不得新增表/配置/连接池。",
    "evidence": "agent-run-efficiency.backend.design.md §3.2 D-13、§3.6 cleanup_orphan_outputs、§3.7；E-01/E-02/S-11/B-06/B-16"
  }
]
```

### Log

- [2026-12-22] created
- [2026-12-21T18:43:54.796Z] started tests=906f02d212f3

### Verification

- 尚未执行
- 2026-12-21T18:50:18.746Z PASS commands=1/1 executed=1 deduped=0 elapsed=15021ms tests=906f02d212f3 head=ffe1333744b1 dirty=1
  - regression PASS exit=0
## TASK-009: 移除平台密钥扫描拒绝并保留平台凭据脱敏（FEAT-05）

- **Status**: done
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-07、3.6–3.7、INV-07、NFR-SEC-01、P-34/P-58
- **Scenarios**: S-08, E-07, B-14
- **Spec-Refs**: secret/harness-secret, artifact/harness-skill, frontend/harness-frontend, i18n/harness-i18n, logging/harness-log, test/harness-test
- **Paths**: apps/console-platform/backend/src/muad_console_platform/infrastructure/skill_validator.py, apps/console-platform/backend/src/muad_console_platform/application/skill_service.py, apps/console-platform/backend/src/muad_console_platform/application/skill_draft_service.py, apps/console-platform/frontend/src/modules/skill-management/SkillImportModal.tsx, apps/console-platform/frontend/src/locales/**, apps/agent-worker/src/muad_agent_worker/application/schedule_drafts.py, apps/agent-runtime/src/muad_agent_runtime/application/worker_errors.py, config/api-messages.yaml, packages/logging-kit/src/muad_logging/redaction.py, tests/console_skill/test_validator_boundaries.py, tests/console_skill/test_import_api.py, tests/console_skill/test_javascript_package.py, tests/frontend/test_skill_module_contract.py, tests/agent_worker/test_scheduled_v2_drafts.py, tests/acceptance/test_secret_consumers.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/console_skill/test_validator_boundaries.py",
      "tests/console_skill/test_import_api.py",
      "tests/console_skill/test_javascript_package.py",
      "tests/frontend/test_skill_module_contract.py",
      "tests/agent_worker/test_scheduled_v2_drafts.py",
      "tests/acceptance/test_secret_consumers.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

按产品口径移除平台对 Skill 自带业务配置/密钥的扫描拒绝：删除/停用 `skill_validator._scan_secrets` 在导入/新版本/草稿 review/submit 的拒绝路径、`SECRET_SCAN` 检查与 `SECRET_DETECTED` 错误映射/文案/UI/前端契约及测试；保留路径/扩展/manifest/嵌套压缩/大小文件数等其他校验。Skill 包、草稿、`SKILL_DATA_DIR` 可原样上传/保存/读取/执行含业务密钥配置；平台 Owner 凭据保护与全局日志/事件/导出既有 redaction 不变。明确共享数据中的业务密钥边界：若业务密钥写入共享 `data/`，同 Agent 下正式 Skill 均可读取；建议自身密钥放独立子目录/明确共享范围；平台 Owner 凭据不得入共享目录。同步 secret 两条规则、harness-skill 导入失败规则及过时约定说明。定时任务 Draft 的 `instruction/name/context/payload` 凭据检查保持原有 `SECRET_DETECTED` 拒绝，不属于 Skill 业务密钥放宽范围。

- **Invariants / Failure cases**: 不变量 INV-07/NFR-SEC-01：Skill 业务密钥文件链路不拒绝、不替换、不额外脱敏；平台 Owner 凭据不得进日志/快照/审计/导出/API/共享目录（既有 canary）；不新增注入通道/不新增平台拦截；其余包校验错误原因/封套不变；移除错误码/文案后不残留不可达 UI 分支；定时任务 Draft 敏感字段仍以 `SCHEDULE_DRAFT_INVALID/SECRET_DETECTED` 拒绝且不回显。
- **Verification**: 测试覆盖含 `config/ti_source.json` 业务密钥的 Skill 包/草稿导入、保存、读取、review、submit、执行通过；Skill 包 validator 原 SECRET_DETECTED/SCAN 测试改允许路径，定时任务 Draft `SECRET_DETECTED` 拒绝用例保持；平台凭据 canary 与 redaction 测试保持通过；S-08/E-07/B-14 与前端契约回归；确认共享密钥边界文档化。
- **Non-goals / Compatibility**: 不改 `self-skill-review` 脚本（TASK-010）；不新增平台密钥注入；不对 Skill 业务密钥文件做脱敏/拦截；不改平台凭据 Owner 表/解析链路；不新增共享数据密钥隔离机制（后续评估 Q-11）；不放宽定时任务 Draft 的 `schedule_drafts.scan_draft_secrets` / `SECRET_DETECTED` 保护。

### Checklist

- [x] 平台 validator/service/UI/messages 移除业务密钥拒绝
- [x] Skill 包 validator 原 SECRET 拒绝测试转为通过并保留其他非法包校验；定时任务 Draft 密钥拒绝测试保持
- [x] 平台 redaction/凭据 canary 回归通过
- [x] 共享业务密钥边界说明与 secret 规则 Delta/过时约定同步

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "secret/harness-secret",
    "ref": "RULE-secret-001",
    "before": "密钥明文存于各 Owner 表（模型 `control.model_credential.api_key`、Bot `secret`、MCP `auth_secret`、用户/共享凭据 `credential_json`；平台侧只有历史休眠列 `project_platform.auth_secret`，不得读写），跨表以主键引用，不再使用 `secret_ref`/SecretProvider；密钥不得进入日志、`config_audit_log`、Snapshot、LLM Prompt 或 API 响应（对外以 `*_configured` 表达）；Console 凭据编辑弹窗的**按需回显**是下文列出的受控例外，只允许那一条显式路径回明文。",
    "rule": "密钥明文存于各 Owner 表（模型 `control.model_credential.api_key`、Bot `secret`、MCP `auth_secret`、用户/共享凭据 `credential_json`；平台侧只有历史休眠列 `project_platform.auth_secret`，不得读写），跨表以主键引用，不再使用 `secret_ref`/SecretProvider；**平台 Owner 密钥**不得进入日志、`config_audit_log`、Snapshot、LLM Prompt 或 API 响应（对外以 `*_configured` 表达）；Console 凭据编辑弹窗的**按需回显**是下文列出的受控例外，只允许那一条显式路径回明文；**Skill 自带业务配置/密钥不在此禁令范围**，允许随 Skill 包、草稿、`SKILL_DATA_DIR` 上传、保存、读取、执行，平台文件链路不因业务密钥拒绝或强制脱敏；平台全局日志/事件/导出仍按既有 `muad_logging.redaction` 脱敏。",
    "evidence": "agent-run-efficiency.backend.design.md §3.2 D-07、§3.7；S-08/E-07"
  },
  {
    "id": "DELTA-002",
    "op": "update",
    "target": "secret/harness-secret",
    "ref": "RULE-001",
    "before": "密钥不得进入 CanonicalEvent、`tool_call_audit`、`egress_audit`、`model_invocation_audit`、IM 出站消息、Skill package 及其 `SKILL.md`；验收以 canary 反查的实际表范围为准。",
    "rule": "平台 Owner 密钥不得进入 CanonicalEvent、`tool_call_audit`、`egress_audit`、`model_invocation_audit`、IM 出站消息；Skill 自带业务配置/密钥允许随 Skill 包、草稿及 `SKILL_DATA_DIR` 上传、保存、读取、执行，不因业务凭据被平台或 `self-skill-review` 按凭据拒绝；平台全局日志/事件/导出仍按既有 redaction 脱敏；验收以 canary 反查的实际表范围为准。",
    "evidence": "agent-run-efficiency.backend.design.md §3.2 D-07、§3.7；S-08/E-07"
  },
  {
    "id": "DELTA-003",
    "op": "add",
    "target": "artifact/harness-skill",
    "rule": "Skill 包导入、草稿 review/submit 的失败原因不得包含“命中密钥扫描”，也不得因 Skill 自带业务配置/密钥拒绝合法包；其余稳定失败原因（缺 SKILL.md、非法路径、不支持的文件类型、嵌套压缩包、大小或文件数、manifest 不合法等）继续显式返回并可定位。",
    "evidence": "agent-run-efficiency.backend.design.md §3.2 D-07、§3.6/§3.7；S-08/E-07"
  }
]
```

### Log

- [2026-12-22] created
- [2026-12-21T18:50:32.394Z] started tests=c4a85538059c

### Verification

- 尚未执行
- 2026-12-21T18:56:12.770Z PASS commands=1/1 executed=1 deduped=0 elapsed=15276ms tests=c4a85538059c head=94483f77cbfc dirty=1
  - regression PASS exit=0
## TASK-010: self-skill-review SS-R012 业务凭据规则同步（FEAT-05）

- **Status**: done
- **Depends**: TASK-009
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-07、3.7–3.8、INV-07、P-39/P-58
- **Scenarios**: S-08, E-07, B-14
- **Spec-Refs**: secret/harness-secret, artifact/harness-skill, test/harness-test
- **Paths**: skills/self-skill-review/scripts/check.py, skills/self-skill-review/references/rules.md, skills/self-skill-review/SKILL.md, tests/skills/self_skill_review/test_check.py, tests/skills/self_skill_review/fixtures/**, tests/skills/test_self_skill_creator_guidance.py, tests/skills/test_self_skill_execute_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/skills/self_skill_review/test_check.py",
      "tests/skills/test_self_skill_creator_guidance.py",
      "tests/skills/test_self_skill_execute_contract.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

按统一业务密钥策略修订内置 `skills/self-skill-review` 的 SS-R012：保留 `INTERNAL_URL_RE` 内部地址/硬编码内部 URL 检查并继续报 error；移除/放宽 `CREDENTIAL_RE` 对业务凭据硬编码的 error；同步规则文档、SKILL.md、fixtures 与测试，避免平台通过后 Agent 自评因业务密钥反复修改配置。同步共享数据中业务密钥可见边界说明（同 Agent 共享目录可见，建议独立子目录/明确范围），并核对 self-skill-creator→review 完整开发闭环（B-14）不被规则误伤。

- **Invariants / Failure cases**: 不变量 INV-07/SEC：自评凭据规则与平台文件链路口径一致（业务密钥允许/不报 error），内部 URL 仍报 error；报告格式/其他规则不变；平台 Owner 凭据保护仍由平台规范/canary 负责；不新增依赖/不弱化内部地址检测；共享数据规范不影响业务密钥可用性。
- **Verification**: 单测覆盖含业务密钥 config 的草稿/包自评不报 SS-R012 凭据 error、内部 URL 仍报 error、其余规则 fixtures 不变；S-08/E-07/B-14；确认平台扫描移除（TASK-009）与自评结果一致。
- **Non-goals / Compatibility**: 不新增/修改平台 validator 扫描逻辑（TASK-009）；不引入密钥注入/隔离机制；不改变自评报告 schema/退出码契约；不修改共享数据目录路径。

### Checklist

- [x] check.py 拆分内部 URL 与业务凭据检查
- [x] rules.md/SKILL.md/fixtures 与测试同步
- [x] 平台/自评双链路对业务密钥/内部 URL 结果一致回归

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created
- [2026-12-21T18:56:25.572Z] started tests=d02f66105892

### Verification

- 尚未执行
- 2026-12-21T18:57:42.464Z PASS commands=1/1 executed=1 deduped=0 elapsed=18320ms tests=d02f66105892 head=e73d0a1f3e8d dirty=1
  - regression PASS exit=0

## TASK-011: 消除首次登记事务内重复查重（B-06 性能优化）

- **Status**: done
- **Depends**: TASK-007
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-05、NFR-PERF-08/10、B-06、二次性能评审
- **Scenarios**: B-06, S-09, S-11, E-02
- **Spec-Refs**: artifact/harness-skill, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, tests/agent_runtime/test_artifact_output_registration.py, tests/agent_runtime/test_output_registration_performance.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_runtime/test_artifact_output_registration.py",
      "tests/agent_runtime/test_output_artifacts.py",
      "tests/agent_runtime/test_artifact_results.py",
      "tests/test_artifact_store_immutable.py",
      "tests/agent_runtime/test_output_registration_performance.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

针对 B-06 本地 A/B 确认的小文件首次登记 P95 退化，先做正常路径减法：删除 `OutputArtifactWriter._registration_transaction_body` 在 `dedupe && relative_path` 下的事务内重复预查重。入口预查重命中仍直接返回零文件读取；未命中完成流式暂存后，直接执行 `INSERT ... ON CONFLICT DO NOTHING RETURNING`，成功即提交，仅当冲突返回空时再按既有查询读取获胜行；保留 `uq_artifact_output_registration` 唯一索引、并发 loser 清理、提交不确定跨重试保护和取消语义。同步补齐首次登记仅执行一次既有行查询的回归，并按新查询次数调整连续异常组合测试。

- **Invariants / Failure cases**: 不变量 INV-03/04/06/10/11：唯一索引与 `ON CONFLICT DO NOTHING` 保证并发只留一行；首次正常登记仅入口预查重一次既有行查询（不再有事务内重复查询）；冲突/并发 loser 仍只清理自己发布的 key；提交不确定、核实失败、取消均不得删除已提交自身文件；重复命中零读、不可变发布、单连接 advisory lock/unlock、16MiB 流式内存收益保持不变；不新增表/迁移/配置/索引/锁/连接池；不改变 append/save/导出/交付契约。
- **Verification**: 新增 `test_fresh_register_queries_existing_rows_once_for_precheck` 断言正常首次登记 `_registered_id_in` 仅调用 1 次（入口预查重）；既有冲突获胜行读取/清理、提交确认丢失、核实失败、lookup 失败、取消、DB 失败回归通过；执行 TASK-007 声明回归及输出/媒体/附件不可变性回归；本地 B-06 A/B 复测并留档（TASK-011 后小文件/并发仍高于 5% 预警线时不得宣称 B-06 通过，后续锁/批量优化另行评估）。
- **Non-goals / Compatibility**: 本任务不改变 advisory lock 实现/连接复用（后续性能任务评估）；不做多文件批量预查重或线程调度合并（后续评估）；不取消孤儿清理保护、不变更锁/事务安全边界；不调整性能验收阈值。

### Checklist

- [x] 移除事务内重复预查重并保留冲突后查回/首次唯一约束语义
- [x] 首次正常登记查询次数与并发/提交不确定/取消回归通过
- [x] TASK-007 声明回归与共享输出调用方回归通过
- [x] 本地 B-06 A/B 复测并记录剩余风险

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created
- [2026-12-22T12:50:20.154Z] started tests=56b854b97356

### Verification

- 尚未执行
- 2026-12-22T12:50:54.140Z PASS commands=1/1 executed=1 deduped=0 elapsed=24189ms tests=56b854b97356 head=31cc7b14722f dirty=1
  - regression PASS exit=0

## TASK-012: 优化登记锁与连接使用（B-06 性能优化）

- **Status**: done
- **Depends**: TASK-011
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-05、NFR-PERF-04/08/10、B-06、性能复测评审
- **Scenarios**: B-06, S-01, S-09, S-11, E-01, E-02, B-16
- **Spec-Refs**: artifact/harness-skill, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, tests/agent_runtime/test_artifact_output_registration.py, tests/agent_runtime/test_output_registration_performance.py, tests/agent_runtime/test_attachment_tools.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_runtime/test_artifact_output_registration.py",
      "tests/agent_runtime/test_output_registration_performance.py",
      "tests/agent_runtime/test_output_artifacts.py",
      "tests/agent_runtime/test_artifact_results.py",
      "tests/agent_runtime/test_attachment_tools.py",
      "tests/test_artifact_store_immutable.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

针对小文件首次登记固定开销，将登记流程改为单物理 `AsyncConnection` 分阶段使用：入口预查重使用连接 `AUTOCOMMIT`（避免读事务 rollback 往返，结束后切回默认隔离）；预查重连接释放后再在无事务/无锁、不占用池连接状态完成 `open_file_no_follow`+`stage_stream`；暂存完成后再取短连接，先取得 `(tenant_id, storage_key)` 派生的 `pg_advisory_xact_lock`，再 `publish_staged` 文件先于行、文本参数化 `INSERT ... ON CONFLICT DO NOTHING RETURNING`/提交；事务提交/回滚自动释放锁，去掉正常路径 session lock/unlock 与 rollback 往返。提交不确定重试每次事务重新取得 xact lock，并确保最终 key 存在（如间隙被清理则从保留 staged 重新发布）；提交不确定/取消显式丢弃连接。缓存 miss 暂存失败补一次按路径+校验和 DB 核实：已有登记复用并回填缓存，否则保留原错误。保留 `save`/`append_artifact` 共用发布协议与 append 逻辑锁。

- **Invariants / Failure cases**: 不变量 INV-03/04/06/10/11：流式暂存阶段不占池连接（预查重/失效 fallback 与发布顺序连接、正常缓存 miss 发布一次连接），无并发双连接/锁泄漏；`stage_stream` 校验完成前不取锁/不持行事务；锁覆盖最终 key 发布至提交，清理端 `pg_try_advisory_lock` 同 key 锁忙跳过；提交不确定/取消不删除已提交自身文件，最终 key 缺失时重试从 staged 重发；快照陈旧 miss 暂存遇到源缺失/变化时按路径+校验和 DB 复核，存在合法登记复用否则保留原错；冲突/失败 loser 只清自己的 key/staged；并发失败注入、取消、append/save、16MiB 内存/事件循环收益保持；不新增表/迁移/配置/连接池。
- **Verification**: `test_register_lock_is_after_stage_and_before_publish_and_released` 验证 stage 不占池连接/不加锁、事务锁覆盖 publish 至提交、完成后释放；`test_register_cancel_releases_xact_lock_and_discards_stage` 验证取消释放锁并清理 staged；`test_stale_snapshot_miss_reuses_registered_file_when_source_deleted` 与失败保留原错测试通过；既有预查重/冲突 winner/提交确认丢失/核实失败/取消/DB 失败回归与 append/媒体/附件调用方回归通过；本地 B-06 A/B 复测留档（见 TASK-014）。
- **Non-goals / Compatibility**: 不改变 append logical lock 与公共错误码；不调整性能阈值；不改变目标 PVC/NFS 部署；批量缓存边界见 TASK-013。

### Checklist

- [x] 单物理连接 + AUTOCOMMIT 预查重 + 事务级 xact lock 流程实现
- [x] stage 前无锁/发布至提交持锁/完成或取消释放测试通过
- [x] 提交不确定/取消/冲突/DB 失败与 append/save 调用方回归通过
- [x] 16MiB 内存/事件循环与重复登记收益保持

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created
- [2026-12-22T13:31:19.803Z] started tests=c30d092fb89c

### Verification

- 尚未执行
- 2026-12-22T13:32:14.128Z PASS commands=1/1 executed=1 deduped=0 elapsed=54156ms tests=c30d092fb89c head=0175862e34b9 dirty=1
  - regression PASS exit=0
## TASK-013: 批量预查重与线程调度优化（B-06 性能优化）

- **Status**: done
- **Depends**: TASK-012
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-05、NFR-PERF-08/10、B-06、性能复测评审
- **Scenarios**: B-06, S-09, E-02
- **Spec-Refs**: artifact/harness-skill, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, tests/agent_runtime/test_artifact_output_registration.py, tests/agent_runtime/test_output_registration_performance.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_runtime/test_artifact_output_registration.py",
      "tests/agent_runtime/test_output_registration_performance.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

落地多文件批量预查重：为 `OutputArtifactWriter` 增加按当前 Run 的一次性已登记 `(relative_path, checksum) -> artifact_id` 快照缓存（单条批量查询，上限 `_REGISTERED_CACHE_LIMIT`；加载超限回退逐键查重；后续写入新增条目同样检查上限，达限时清空快照并进入逐键查询路径）。同一 writer 后续首次登记直接使用快照判定未命中（不再每文件入口查重），已登记重复命中直接从内存返回且不打开数据库连接/不读文件；成功/冲突结果写回缓存，异常/提交不确定/取消及快照陈旧 miss 暂存失败时失效/核实回填。线程调度评估：`stage_file`/`publish_staged`/`discard_staged` 均保持 `to_thread` 不阻塞事件循环；publish 必须先于 commit 且 staged 在提交确认前必须保留用于重试重发，避免将 discard 合并进 publish 破坏异常恢复，保留独立 discard 线程调用。

- **Invariants / Failure cases**: 批量快照按 tenant+run+artifact_type+is_deleted=false 限定；超限回退现有一致性查询；缓存仅加速入口预查重，最终并发冲突仍由唯一表达式索引 + `ON CONFLICT` 冲突查回决定；缓存不替代事务内冲突读回/loser 清理；异常/不确定/取消缓存失效，避免把已提交行误判缺失；重复命中零读取、零连接、无锁/写事务；新 writer 可加载已存在行并零读复用；不新增表/索引/配置/连接池；不新增加载整文件内存/事件循环同步 IO。
- **Verification**: 新增新 writer 预加载已有行零读回归、首次登记批量预加载不逐键查重回归、缓存写入达限清空回退回归、已有覆盖 list/hash 语义全部保留；`test_register_conflicts...` 验证缓存陈旧 miss 时唯一索引冲突读回 winner 并清理 loser；并发/重复/16MiB 性能用例通过；线程调度评估结论与证据记录在 REPORT/TASK-013 文档。
- **Non-goals / Compatibility**: 不新增跨请求/跨进程共享缓存或后台预取；不为批量登记改变调用方失败顺序/响应契约；不改 append/save 同步路径；不取消孤儿清理锁保护。

### Checklist

- [x] 按 Run 批量预加载已登记快照缓存与上限回退实现
- [x] 重复命中零连接/零读取、新 writer 复用已有行测试通过
- [x] 陈旧缓存 miss 冲突读回/清理与失败后缓存失效测试通过
- [x] 线程调度合并评估完成并保持 stage/publish/discard off-loop 与重试 staged 保留

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created
- [2026-12-22T13:32:22.355Z] started tests=53e552ed0ea8

### Verification

- 尚未执行
- 2026-12-22T13:32:36.144Z PASS commands=1/1 executed=1 deduped=0 elapsed=13627ms tests=53e552ed0ea8 head=0175862e34b9 dirty=1
  - regression PASS exit=0
## TASK-014: B-06 新旧版本性能回归复测与留档

- **Status**: done
- **Depends**: TASK-013
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-13、NFR-PERF-08/10、B-06、性能复测评审
- **Scenarios**: B-06
- **Spec-Refs**: test/harness-test, artifact/harness-skill
- **Paths**: tests/agent_runtime/test_output_registration_performance.py, tests/agent_runtime/test_orphan_output_cleanup.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_runtime/test_output_registration_performance.py",
      "tests/agent_runtime/test_orphan_output_cleanup.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

执行 B-06 本地新旧版本同环境性能回归：以旧版基线提交 `293880e6` 与优化后工作树，在同一主机/独立 PostgreSQL/本地文件系统用同一基准脚本比较 100 小文件首次登记 P50/P95、32 并发登记总耗时/P95、重复登记命中、16MiB 峰值内存/事件循环最大间隔/advisory lock 泄漏/一致性；补充孤儿清理与共享单树扫描/压缩 CPU 对照。验收目标：小文件首次登记 P95 与 32 并发 P95 相对基线退化不超过 5%，既有 16MiB/重复登记/锁释放收益不退化。目标环境真实 RWX PVC/NFS、生产八项完整基线与人工验收仍作为场景 B-06 未确认项留档，不在本任务假通过。

- **Invariants / Failure cases**: 所有结果保留原始 run JSON/脚本/环境信息；不得用不同数据集/缓存假象替代同条件；零行有文件/误删/锁泄漏/内存超界记失败；若本地 P95 仍超 5% 不得标记 B-06 达标；目标环境缺失须显式保留为未确认而非通过。
- **Verification**: 本地同机交替 3 轮 A/B 复测：小文件首次登记 P50/P95 3.390→3.131ms（-7.6%）/4.494→4.356ms（-3.1%），32 并发 wall/P95 114.34→100.67ms（-12.0%）/112.05→94.56ms（-15.6%），均满足 P95 退化 ≤5%；重复登记 -99.5%/-99.6% 零连接零读、16MiB 内存 -87.6%/耗时 -32.5%/事件循环 -78.8%、advisory lock 泄漏 0；`test_output_registration_performance.py` 与 `test_orphan_output_cleanup.py` 回归通过；证据写入 `.data/acceptance/agent-run-efficiency/evidence/perf-b06-task014-local-ab.json` 与 REPORT。
- **Non-goals / Compatibility**: 不修改性能阈值掩盖退化；不替代运维目标环境 PVC/NFS 压测、企微真实业务 E2E、S-12/B-05/B-06 最终人工验收；不新增性能配置项。

### Checklist

- [x] 同机新旧版 A/B 小文件 P50/P95 与并发 P95 目标复测
- [x] 16MiB 内存/事件循环、重复登记零读、锁泄漏收益保留
- [x] 证据/脚本/REPORT/scenarios 更新并保留目标环境未确认说明

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created
- [2026-12-22T13:32:40.980Z] started tests=5ed5d5f45700

### Verification

- 尚未执行
- 2026-12-22T13:33:03.885Z PASS commands=1/1 executed=1 deduped=0 elapsed=22749ms tests=5ed5d5f45700 head=0175862e34b9 dirty=1
  - regression PASS exit=0
