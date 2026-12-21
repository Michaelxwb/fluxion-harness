---
{"version":1,"requirement":"agent-run-efficiency"}
---
# Tasks: agent-run-efficiency

依据同目录 PRD v0.10、backend design v1.4 与人工验收场景 `agent-run-efficiency.scenarios.md`。实现遵循 CLAUDE.md、相关 Spec 与项目约定；不新增表/迁移/配置/连接池，不做兼容层/双写。性能防退化是明确验收要求：NFR-PERF-08~10 与 B-06 八项基线（同环境 P95 退化 >5% 为初步预警线，最终门槛按基线波动确认）纳入相关 TASK 的 Verification/Checklist；未实测前不宣称性能结论。

实施顺序：
- 第一批 P0 执行效率（FEAT-01/03/平台侧）：TASK-001～TASK-005。
- 第二批 P0 数据隔离与可靠性（FEAT-04/07）：TASK-006～TASK-009（006→007、008→009 有依赖；其余可并行）。
- 第三批 P1 业务 Skill 性能（FEAT-02 与 FEAT-03 Skill 脚本）：因 Q-03 尚未获取 `incident-auto-response` 源码，按 design 的 deferred 约定不列入本需求可执行 TASK；由独立 Skill 需求承接 S-10/B-04，平台侧不等它。
- 第四批 P1 业务密钥策略（FEAT-05）：TASK-010→TASK-011。
- 人工场景 B-05（迁移排空发布顺序）按 TASK-006/007 的部署/迁移 checklist 执行；B-06 性能基线按 TASK-001/006/007/008/009 的观测/测试项留档。

## TASK-001: fit_history working 优先与降级占位文案（FEAT-01）

- **Status**: draft
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-01、3.6–3.7、INV-02、RISK-01
- **Scenarios**: S-02, E-03, B-03, B-06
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

把 `fit_history` 的预算填充顺序改为先 `working`（当前 Run）后 `older`（历史），在既有 budget/pinned/prefix/head/最新完整轮保护后分配预算；改写 `_omitted_result_text` 降级占位，使其不再直接诱导按原参数重读，而是提示按可用分页/原文引用方式续读。保留既有压缩失败退原历史、降级可见与审计语义。

- **Invariants / Failure cases**: 不变量 INV-02：预算不变、保护集合不变、仍不足才 degraded/drop 且可见记录；重复读因果未证实，验收同时看工作集保留率/重复读率/Token 完成率，固定轨迹/序列回放只验证结构不宣称调用次数下降；无新表/配置/runner seam；压缩耗时不明显退化（B-06）。
- **Verification**: 合成用例对比 older-heavy 与 working-heavy 预算分配、保护集合和降级 outcome；场景 S-02/E-03/B-03；性能回归记录见 B-06；现有压缩/摘要/回滚测试不得回归。
- **Non-goals / Compatibility**: 不实现 RunReadLedger 可见性短路；不调整 history_budget_tokens/persist_threshold_bytes；不改摘要协议或外置失败整轮回滚；不加入模型行为调用次数硬断言。

### Checklist

- [ ] working 优先填充与既有保护集合/降级语义测试通过
- [ ] 占位文案改写并覆盖需细节时的续读指引
- [ ] 补跑长会话压缩耗时/内存对比并记录 B-06 基线

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created

### Verification

- 尚未执行

## TASK-002: skill_draft read 分页与 reference_payload 续读提示（FEAT-01）

- **Status**: draft
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-02、3.6、INV、S-03/E-04/B-01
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

- **Invariants / Failure cases**: 二进制/目录保持原结构；越界 `offset_line` 空页且 `truncated=false`，仅非法类型/范围报参数错误；不落临时文件；artifact 四键不二次截断；schema `additionalProperties:false` 必须补字段；不新增外部 API。
- **Verification**: 测试覆盖分页拼全、超长行、越界空页、二进制/目录、非法参数、Console read revision、外置引用 read_hint 确定性；S-03/E-04/B-01；检查分页后模型输入字节/Token 下降且不引入文件读取回归。
- **Non-goals / Compatibility**: 不改前端界面；不改变 `read_skill_resource` 既有分页语义与资源上限；不引入新存储或缓存。

### Checklist

- [ ] 纯文本分页 helper 复用并覆盖边界语义
- [ ] draft read schema/response 与 Console revision 同步
- [ ] reference_payload 写入/重建同源并有确定性测试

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

### Verification

- 尚未执行

## TASK-003: Review 无进展 latest/best 状态与检查点恢复（FEAT-01）

- **Status**: draft
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-09、3.4、3.6–3.7、INV-03/08、P-45
- **Scenarios**: S-04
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

扩展 review 进展事实：`FailureState` 按 draft 区分最近一次检查结果 `last=(revision, errors, warnings, findings 摘要)` 与历史最佳进展 `best=(revision, errors)`，随既有检查点 payload 持久化（无 DB 迁移）；`ReviewSignal.review_progress` 从 outcome/恢复链路携带摘要。errors=0 清理；同 draft+同 revision+同 findings/errors/warnings 摘要且 errors>0 的第二次直接特判 NO_PROGRESS（冻结 trigger/source，不依赖 `_count_failure` 阈值）；非相同结果仅 revision 更新且 errors 严格低于 best 时重置计数并更新 best，否则更新 last 按既有阈值计数。

- **Invariants / Failure cases**: 复现表：rev6/errors3 基线继续 → rev7/errors3/findings 变化允许继续 → rev7/errors3/相同停止；检查点恢复后第三次仍停止；errors=0 成功不被误伤；既有 pending output failure 不被 review 清除；保持 `snapshot#RULE-003/005` 失败状态机语义；不写新事件/表。
- **Verification**: 单测覆盖 second-identical 特判、非改善新 revision 不重置、严格改善重置、errors=0 清理、检查点 to_payload/from_payload 恢复及恢复后再 review；S-04；与现有 `test_failure_state.py` 全量兼容。
- **Non-goals / Compatibility**: 不改 `self-skill-review` 检查规则/输出格式（由 TASK-011 同步策略）；不新增数据库列或迁移；不改变其他失败类型阈值。

### Checklist

- [ ] ReviewSignal/FailureState 最新与最佳状态及持久化完成
- [ ] 第二次相同直接停止与检查点恢复测试通过
- [ ] 确认 pending output 与 errors=0 既有行为不回归

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created

### Verification

- 尚未执行

## TASK-004: 取消/中断后的合成 TOOL 事实与保证边界（FEAT-03 平台侧）

- **Status**: draft
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-10、3.6 ContextBuilder、3.7、INV-08、NFR-REL-01
- **Scenarios**: S-12, E-05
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

在 `context_builder` 历史重建时为无配对 TOOL 结果的未完成 assistant tool_calls 生成合成 TOOL 消息：按后续 CANCEL/中断事实区分用户取消与执行中断，内容明确结果未知（不写成成功/失败）、用户已停止且未再次明确要求不得自动恢复全量执行；保持 assistant tool_calls 与 TOOL 成对。保留既有取消回执展示并核对不自动重新调度。

- **Invariants / Failure cases**: 保持 `snapshot#RULE-003/005/008` 未知语义；不伪造 CANCEL；不改变已完成调用配对；合成消息只是模型可见提示，不构成平台对外部操作幂等的保证；平台不因历史恢复自动重新调度已取消执行，未确认副作用保持未知，外部写入幂等归 Skill；不新增事件写入。
- **Verification**: 单测覆盖用户 CANCEL、无 CANCEL 中断、无结果工具调用配对、已完成调用不变、取消回执/终态渲染回归；S-12/E-05 人工确认模型不自动重启且展示未知；不把模型行为写成 100% 机检。
- **Non-goals / Compatibility**: 不改 `incident-auto-response` 的 `SKILL.md`/脚本（Q-03 deferred）；不引入平台外部写入幂等锁；不新增细粒度进度框架。

### Checklist

- [ ] 合成 TOOL 事实覆盖取消与中断两类来源
- [ ] 验证 tool_calls/TOOL 成对且不写成成功/失败
- [ ] 取消回执/终态与 NFR-REL-01 边界回归通过

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created

### Verification

- 尚未执行

## TASK-005: 导出脱敏与压缩统计双口径修复（FEAT-01/06 可观测）

- **Status**: draft
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-08、3.7 可观测、INV、S-07/B-03
- **Scenarios**: S-07, B-03
- **Spec-Refs**: logging/harness-log, snapshot/harness-snapshot, secret/harness-secret, test/harness-test
- **Paths**: packages/logging-kit/src/muad_logging/redaction.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_service.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_render.py, apps/agent-runtime/src/muad_agent_runtime/application/context_events.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tool_results.py, tests/console_platform/test_execution_export_render.py, tests/console_platform/test_execution_export_business_fields.py, tests/console_platform/test_execution_export_e02.py, tests/console_platform/test_execution_export_e03.py, tests/console_platform/test_execution_export_contract.py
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

- **Invariants / Failure cases**: 平台 Owner 凭据/全局日志/事件/导出 redaction 不得放宽；新增字段 additive、旧导出字段保持；不新增表/事件写库；`partial` 不改名；JSON/Markdown 两侧统计口径一致；不把重复 degraded 事件当唯一重读。
- **Verification**: 导出渲染/契约/业务字段测试覆盖冻结预算可见、双口径、additive payload、partial 命名保留、canary 不变；S-07/B-03；核对导出结果基线与本轮统计。
- **Non-goals / Compatibility**: 不增监控表/新事件流；不改平台设置/压缩配置；不做前端导出页大改（只同步契约必要断言）。

### Checklist

- [ ] history_budget_tokens 在 JSON/Markdown 导出可核验
- [ ] occurrences 与 unique/summary 双口径及 degraded_call_ids 测试通过
- [ ] partial 有意命名与平台 redaction canary 回归通过

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created

### Verification

- 尚未执行

## TASK-006: DataScope helper 与多根用量/配额扫描（FEAT-04 基础）

- **Status**: draft
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-03、3.4、3.6 scan_workspace_usage、3.7、INV-05/06/10、P-50
- **Scenarios**: S-06, B-02, B-05, B-06
- **Spec-Refs**: artifact/harness-skill, worker/harness-worker, test/harness-test
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/**, packages/agent-core/src/muad_agent_core/sandbox/workspace.py, apps/agent-worker/src/muad_agent_worker/worker/workspace_maintenance.py, tests/sdk/test_skill_data_scope.py, tests/agent_core/test_workspace_usage_roots.py, tests/agent_core/test_workspace_quota_warning.py, tests/agent_runtime/test_workspace_maintenance.py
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
      "tests/sdk/test_skill_data_scope.py",
      "tests/agent_core/test_workspace_usage_roots.py",
      "tests/agent_core/test_workspace_quota_warning.py",
      "tests/agent_runtime/test_workspace_maintenance.py"
    ],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在 `muad_skill_sdk` 新增纯路径 DataScope helper：`private_root`、`skill_data_dir`、`draft_data_dir`、`workspace_data_dir`、`private_agent_dir`、`is_private_workspace_path`（拒绝 `skill-drafts`/`draft-tests` 与私有根/越界组件）。扩展 `scan_workspace_usage` 支持 `extra_roots`，一次遍历/同一 pending 栈/共享 `size_bytes`/`file_count`/`file_limit` 预算；`WorkspaceStore.finish`/`refresh_usage` 一次 `to_thread` 一次 `record_usage`；配额/TTL/清理覆盖 `agent_root` 与 `PRIVATE_ROOT/<tenant>/<user>/<agent>`，禁止每 Skill 单独扫描或两树分别扫描相加；核对迁移后旧数据双副本配额口径。

- **Invariants / Failure cases**: 不变量 INV-05/06/10：非法组件抛 `ValueError`，不可读 fail closed `WorkspaceUnavailable`，文件数超 `file_limit` 提前 truncated；DataScope 解析零 DB/行；不迁移草稿/测试数据/`.draft-activity`；配额按两棵物理树实际字节/文件一次计（旧双副本如实计，避免重复占用按 B-05 备份校验后清理旧源/外置备份）；不新增表/配置/查询。
- **Verification**: 单测覆盖 helper 非法组件/路径 traversals/私有根判断、多根扫描合并计数与共享 file_limit 早停、finish/refresh 一次调用、40 Skill 目录遍历次数不随 Skill 数增加、配额双副本核对；S-06/B-02/B-05/B-06；真实 RWX PVC 大目录耗时记录在 B-06。
- **Non-goals / Compatibility**: 不做草稿数据迁移；不新增配额字段/表/每 Skill 配额；不改变租约/释放协议；不在本任务接沙箱挂载（TASK-007 负责）。

### Checklist

- [ ] DataScope helper 与路径拒绝测试通过
- [ ] scan_workspace_usage 多根单次遍历/共享预算完成
- [ ] WorkspaceStore 收尾一次记录且 TTL/清理覆盖两棵树
- [ ] 核对 B-05 迁移配额双副本口径并记录 B-06 扫描基线

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created

### Verification

- 尚未执行

## TASK-007: PRIVATE_ROOT 隔离、最小挂载、宿主拒绝与 JS 边界（FEAT-04）

- **Status**: draft
- **Depends**: TASK-006
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-03、3.3–3.7、INV-01/05、3.8、P-38/P-44
- **Scenarios**: S-05, S-06, S-09, S-13, E-06, B-02, B-05, B-06
- **Spec-Refs**: artifact/harness-skill, snapshot/harness-snapshot, test/harness-test
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/**, packages/agent-core/src/muad_agent_core/sandbox/workspace.py, packages/agent-core/src/muad_agent_core/sandbox/workspace_shell.py, packages/agent-core/src/muad_agent_core/sandbox/bwrap.py, packages/agent-core/src/muad_agent_core/skill/sandboxed.py, packages/agent-core/src/muad_agent_core/skill/draft_shell.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/final_media.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/draft_test_workspace.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, docs/operations/sandbox-solution.md, docs/operations/legacy-skill-migration.md, tests/contracts/test_skill_sandbox_contracts.py, tests/agent_core/test_sandboxed_skill_executor.py, tests/agent_core/test_skill_output_path.py, tests/agent_core/test_skill_data_domain.py, tests/agent_runtime/test_workspace_file_tool.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/agent_worker/test_workspace_assembly.py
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
      "tests/agent_core/test_skill_data_domain.py",
      "tests/agent_runtime/test_workspace_file_tool.py",
      "tests/agent_runtime/test_workspace_shell_tool.py",
      "tests/agent_worker/test_workspace_assembly.py"
    ],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

接入正式 Python Skill 数据域 `<PRIVATE_ROOT>/<tenant>/<user>/<agent>/skills/<skill_key>/data`（`WORKSPACE_ROOT` 内、`agent_root` 外）：`SkillExecutionRequest` 新增受信 `skill_key` 并分离 host workspace 与 sandbox mount root；正式 Python 沙箱 temp root 仅 bind 本次自身 data/outputs，草稿沙箱使用原位 `draft-tests/<draft_id>/data`；`workspace_shell` bwrap 空挂载/tmpfs 隐藏 `skill-drafts`/`draft-tests`；共享宿主 `resolve_workspace_path/resolve_workspace_file` 拒绝这些前缀、canonical symlink 目标及私有根路径（`read_workspace_file`/`deliver_artifact(path)`/FinalMedia/workspace shell cwd 同防）；Worker 两条路径传 `skill_key`；JS/offline 分支保持 temp isolated workspace/断网/无 platform/egress/不挂任何技能数据域或共享工作区数据（RULE-020）；同步迁移/排空/回滚与规范说明文档。

- **Invariants / Failure cases**: 不变量 INV-01/05：旧镜像/回滚只挂 agent_root 看不到 PRIVATE_ROOT；禁止挂整个 agent_root；JS/offline 不传/不挂数据域且不能关闭隔离；草稿/测试数据/`.draft-activity` 原位不迁移；不做旧 `data/` 读取兼容；同 Skill 并发按原子写约定不加锁；配额/TTL/清理覆盖两棵树；发布迁移顺序为排空→归属确认备份→迁移校验→部署→冒烟→恢复业务，回滚保留旧 data/新私有根且不自动双写。
- **Verification**: 契约/单测断言 bwrap 挂载项、私有根拒绝（含 symlink/点路径/cwd）、Worker 两路径传参、JS 无数据挂载、草稿原位；S-05/S-06/S-09/S-13/E-06/B-02；真实 bwrap/JS 场景按 scenarios 人工记录；B-05 运维迁移/回滚清单与配额双副本核验；B-06 40 Skill 扫描基线由 TASK-006 共同提供。
- **Non-goals / Compatibility**: 不迁移 `skill-drafts`/`draft-tests`/`.draft-activity`/outputs/deliverables；不统一 outputs/deliverables；不新增表/配置；不改 Skill 包 invocation/results 契约；不实现 FEAT-02/03 Skill 脚本（deferred）。

### Checklist

- [ ] DataScope 接入所有正式 Python/草稿/Worker/沙箱路径
- [ ] 宿主/workspace shell 拒绝与 bwrap 隐藏经真实/契约验证
- [ ] JS/offline 无共享数据挂载回归通过
- [ ] 迁移/排空/回滚与文档（sandbox-solution/legacy-migration）同步

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "artifact/harness-skill",
    "rule": "正式 Python Skill 的持久数据域按 `skill_key` 置于 `<PRIVATE_ROOT>/<tenant>/<user>/<agent>/skills/<skill_key>/data`（`PRIVATE_ROOT=<WORKSPACE_ROOT>/.muad`，位于 `WORKSPACE_ROOT` 内、`agent_root` 外，不进 agent_root 挂载）；草稿测试数据 `draft-tests/<draft_id>/data`、`skill-drafts/`、`.draft-activity` 原位保留不迁移。正式 Python Skill/草稿沙箱只挂本次自身 data 与 outputs；workspace shell/宿主工具不得访问或拒绝 `skill-drafts`/`draft-tests` 及私有根路径（含 symlink 解析目标）；正式 JavaScript/offline 入口遵守既有断网隔离且不挂任何技能数据域/共享工作区数据。配额/TTL/用量统计与清理覆盖 `agent_root` 与 `PRIVATE_ROOT/<tenant>/<user>/<agent>`，用量统计合并一次遍历共享文件数/字节预算，禁止每个 Skill 单独全量扫描；旧 `<agent_root>/data` 不再作为正式 Skill 共享数据目录。",
    "evidence": "agent-run-efficiency.backend.design.md §3.2 D-03、§3.5、INV-01/05；S-05/S-06/S-13/E-06/B-02/B-06"
  }
]
```

### Log

- [2026-12-22] created

### Verification

- 尚未执行

## TASK-008: 输出收尾登记流式化、单连接锁与提交不确定安全（FEAT-07）

- **Status**: draft
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-05、3.6、3.7、INV-03/04/06/10、P-40/P-43/P-49
- **Scenarios**: S-01, S-09, S-11, E-01, E-02, B-06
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

- **Invariants / Failure cases**: 不变量 INV-03/04/06/10：不可变 `os.link` 语义不变；checksum/size 一致才发布；不持 PG 行事务跨文件复制；同 key 并发 loser 不碰赢家；提交不确定不产生有行无文件；锁/连接不泄漏（测试后 advisory locks 归零）；小文件锁开销只发生在 stage 校验后；重复登记已有 checksum 的 `OutputFile` 零读（路径交付仍先算 checksum）。
- **Verification**: 现有登记/输出/不可变性测试迁移并补故障注入：COMMIT 在飞后成功、发布后落行前崩溃、并发 loser、取消、预查重命中零读/无锁；新增性能测试对比 100 小文件 P50/P95、16MiB 峰值内存/事件循环不阻塞、高并发无连接池耗尽/锁泄漏；S-01/S-09/S-11/E-01/E-02/B-06 相关项。
- **Non-goals / Compatibility**: 不新增表/配置/第二套不可变发布原语；不统一 outputs/deliverables；不实现最终孤儿扫描（TASK-009）；不改变交付/下载契约。

### Checklist

- [ ] 单连接预查重/stage/锁/短事务/unlock 流程与失败清理完成
- [ ] 提交不确定/崩溃/并发/取消故障注入通过
- [ ] save/append/FinalMedia off-loop 与统一协议完成
- [ ] 100 小文件/16MiB/高并发性能测试记录留档

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created

### Verification

- 尚未执行

## TASK-009: 有界 leader-only 最终孤儿清理（FEAT-07）

- **Status**: draft
- **Depends**: TASK-008
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-05/D-13、3.6 cleanup_orphan_outputs、3.7、INV-09/10、P-43/P-48
- **Scenarios**: E-01, E-02, S-11, B-06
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

新增最终孤儿清理 `cleanup_orphan_outputs`：独立低频率 leader-only 维护节拍（复用现有 `LeaderElector`/`leader_lease` 互斥，不挂高频维护循环/每 Run 路径），流式 `os.scandir` 按确定性 key 前缀分片轮转 + leader 内存游标；单轮最多 `ORPHAN_SCAN_MAX_FILES` 条目且受 `ORPHAN_SCAN_TIME_BUDGET_SEC` 时间预算，达限立即让出；每批收集 `ORPHAN_DB_BATCH_SIZE` 个候选 storage_key 用一次 `WHERE storage_key IN (...)` 批量查询 Artifact 行（禁止逐文件查询）；仅对批量无行的疑似孤儿逐个 `pg_try_advisory_lock` 同 `(tenant_id, storage_key)` + 持锁全新事务二次核实无行后删除，finally unlock/异常丢弃连接；锁忙、DB 查询失败或提交状态无法确认跳过本轮/候选并告警；每轮最多一条连接，拿不到连接/池压力高跳过或退避；覆盖 register/save(bytes)/append_artifact 全部 outbound 写入方。

- **Invariants / Failure cases**: 不变量 INV-09/10：单轮工作量严格有界；单副本 leader；批量查询禁止逐文件 DB；只对疑似孤儿加锁二次核实；不删有行文件、不扫 `.staging`/`skills/**`；DB 失败/提交状态不明不删；不新增表/配置/连接池；清理与 COMMIT 在飞并发安全（宽限期不替代锁协调）。
- **Verification**: 测试覆盖：批量查询次数/单轮预算与游标推进、leader 互斥（多副本仅一个执行）、锁忙跳过、DB 失败跳过、未提交 COMMIT 并发不误删、发布后落行前崩溃真实孤儿超宽限期清理、有行保留、三类 writer 覆盖；S-11/E-02/B-06 大规模产物清理性能；查询/连接/advisory locks 归零断言。
- **Non-goals / Compatibility**: 不新增数据库表/清理状态表/配置；不改 `cleanup_staged` 既有 `.staging` 语义；不清理 `skills/**`/exports/tools 既有规则；不实现新缓存层。

### Checklist

- [ ] 独立 leader-only 低频维护循环与分片/预算/游标实现
- [ ] 批量 Artifact 查询与仅疑似孤儿锁+二次核实完成
- [ ] 大规模 backlog/并发/DB 失败/真实孤儿/有行保留测试通过
- [ ] 更新 harness-skill RULE-002 清理范围规范 Delta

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
    "evidence": "agent-run-efficiency.backend.design.md §3.2 D-13、§3.6 cleanup_orphan_outputs、§3.7；E-01/E-02/S-11/B-06"
  }
]
```

### Log

- [2026-12-22] created

### Verification

- 尚未执行

## TASK-010: 移除平台密钥扫描拒绝并保留平台凭据脱敏（FEAT-05）

- **Status**: draft
- **Depends**: 
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-07、3.6–3.7、INV-07、NFR-SEC-01、P-34
- **Scenarios**: S-08, E-07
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

按产品口径移除平台对 Skill 自带业务配置/密钥的扫描拒绝：删除/停用 `skill_validator._scan_secrets` 在导入/新版本/草稿 review/submit 的拒绝路径、`SECRET_SCAN` 检查与 `SECRET_DETECTED` 错误映射/文案/UI/前端契约及测试；保留路径/扩展/manifest/嵌套压缩/大小文件数等其他校验。Skill 包、草稿、`SKILL_DATA_DIR` 可原样上传/保存/读取/执行含业务密钥配置；平台 Owner 凭据保护与全局日志/事件/导出既有 redaction 不变。同步 secret 两条规则与 harness-skill 导入失败规则/相关约定说明。

- **Invariants / Failure cases**: 不变量 INV-07/NFR-SEC-01：Skill 业务密钥文件链路不拒绝、不替换、不额外脱敏；平台 Owner 凭据不得进日志/快照/审计/导出/API（既有 canary）；不新增注入通道；其余包校验错误原因/封套不变；移除错误码/文案后不残留不可达 UI 分支。
- **Verification**: 测试覆盖含 `config/ti_source.json` 业务密钥的 Skill 包/草稿导入、保存、读取、review、submit、执行通过；原 SECRET_DETECTED/SCAN 测试改允许路径；平台凭据 canary 与红action 测试保持通过；S-08/E-07 与前端契约回归。
- **Non-goals / Compatibility**: 不改 `self-skill-review` 脚本（TASK-011）；不新增平台密钥注入；不对 Skill 业务密钥文件做脱敏/拦截；不改平台凭据 Owner 表/解析链路。

### Checklist

- [ ] 平台 validator/service/UI/messages 移除业务密钥拒绝
- [ ] 原 SECRET 拒绝测试转为通过并保留其他非法包校验
- [ ] 平台 canned redaction/凭据 canary 回归通过
- [ ] secret 规则 Delta 与过时约定/导入原因说明同步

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

### Verification

- 尚未执行

## TASK-011: self-skill-review SS-R012 业务凭据规则同步（FEAT-05）

- **Status**: draft
- **Depends**: TASK-010
- **Source**: agent-run-efficiency.backend.design.md#3.2 D-07、3.7–3.8、INV-07、P-39
- **Scenarios**: S-08, E-07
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

按统一业务密钥策略修订内置 `skills/self-skill-review` 的 SS-R012：保留 `INTERNAL_URL_RE` 内部地址/硬编码内部 URL 检查并继续报 error；移除/放宽 `CREDENTIAL_RE` 对业务凭据硬编码的 error；同步规则文档、SKILL.md、fixtures 与测试，避免平台通过后 Agent 自评因业务密钥反复修改配置。

- **Invariants / Failure cases**: 不变量 INV-07：自评凭据规则与平台文件链路口径一致（业务密钥允许/不报 error），内部 URL 仍报 error；报告格式/其他规则不变；平台 Owner 凭据保护仍由平台规范/canary 负责；不新增依赖/不弱化内部地址检测。
- **Verification**: 单测覆盖含业务密钥 config 的草稿/包自评不报 SS-R012 凭据 error、内部 URL 仍报 error、其余规则 fixtures 不变；S-08/E-07；确认平台扫描移除（TASK-010）与自评结果一致。
- **Non-goals / Compatibility**: 不新增/修改平台 validator 扫描逻辑（TASK-010）；不引入密钥注入机制；不改变自评报告 schema/退出码契约。

### Checklist

- [ ] check.py 拆分内部 URL 与业务凭据检查
- [ ] rules.md/SKILL.md/fixtures 与测试同步
- [ ] 平台/自评双链路对业务密钥/内部 URL 结果一致回归

### Spec Delta

```json
[]
```

### Log

- [2026-12-22] created

### Verification

- 尚未执行
