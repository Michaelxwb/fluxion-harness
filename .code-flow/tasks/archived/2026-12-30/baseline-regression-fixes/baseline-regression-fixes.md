---
{"version":1,"requirement":"baseline-regression-fixes"}
---
# 功能基线修复

五项均可独立验证，按本次风险排序。场景编号对应 [人工验收](baseline-regression-fixes.scenarios.md)，真实渠道和浏览器结果单列。仅修正当前契约，无新迁移或规范变更。

## TASK-001: 技能诊断写入、外置与历史重放保护

- **Status**: done
- **Depends**:
- **Source**: baseline-regression-fixes.backend.design.md#诊断保护
- **Scenarios**: S-01
- **Spec-Refs**: secret/harness-secret#RULE-secret-001, secret/harness-secret#RULE-001, snapshot/harness-snapshot#RULE-001, artifact/harness-skill#RULE-022, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/skill/**, packages/agent-core/src/muad_agent_core/agent/**, packages/agent-core/src/muad_agent_core/tools/**, packages/logging-kit/src/**, apps/agent-runtime/src/**, apps/agent-worker/src/**, tests/agent_runtime/test_skill_diagnostic_redaction.py, tests/test_logging_redaction.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"skill-diagnostics","argv":[".venv/bin/python","-m","pytest","-q","tests/agent_runtime/test_skill_diagnostic_redaction.py","tests/agent_runtime/test_skill_failure_envelope_contract.py","tests/test_logging_redaction.py"],"timeout":300}
]
```

### Description

FEAT-01 / R1。在生成诊断结果前清理，旧记录在读取边界处理。以嵌套随机串验证预览、外置和请求安全。保留完成事实、失败回退、业务配置和原始历史，不新增持久化或全量改写。

### Checklist

- [x] 覆盖 Runtime 和 Worker 生成及恢复入口，普通字段和业务数据保持可用
- [x] 验证内联、外置、回退以及旧结果进入后续请求时的脱敏

### Spec Delta

```json
[]
```

### Log

- [2026-12-30] created
- [2026-12-30T02:34:33.091Z] started tests=3dfd760ba860
- [2026-12-30T02:50:08.340Z] reopen: 补验旧预览截掉 stderr 键名后的纯文本诊断，保护历史外置引用。
- [2026-12-30T02:58:01.565Z] reopen: 将结构化诊断解析从超长的共享脱敏函数中独立，复核重放、详情与报告。

### Verification

- 2026-12-30T02:44:32.614Z PASS commands=1/1 executed=1 deduped=0 elapsed=33229ms tests=3dfd760ba860 head=94fbe2b5bdc7 dirty=1
  - skill-diagnostics PASS exit=0
- 2026-12-30T02:53:09.358Z PASS commands=1/1 executed=1 deduped=0 elapsed=40968ms tests=3dfd760ba860 head=94fbe2b5bdc7 dirty=1
  - skill-diagnostics PASS exit=0
- 2026-12-30T02:58:48.208Z PASS commands=1/1 executed=1 deduped=0 elapsed=30888ms tests=3dfd760ba860 head=94fbe2b5bdc7 dirty=1
  - skill-diagnostics PASS exit=0

## TASK-002: 企微同批完整性与等待边界

- **Status**: done
- **Depends**:
- **Source**: baseline-regression-fixes.backend.design.md#同批裁决
- **Scenarios**: S-02, S-03, B-01, E-02
- **Spec-Refs**: im/harness-im#RULE-im-002, im/harness-im#RULE-010, im/harness-im#RULE-012, im/harness-im#RULE-015, test/harness-test#RULE-test-001
- **Paths**: packages/im-core/src/**, apps/im-connector/src/**, apps/im-gateway/src/**, packages/contracts/src/muad_contracts/channel.py, tests/im_core/**, tests/gateway/**, tests/im_connector/**, tests/acceptance/im_gateway/test_connector_attachment_integrity.py, docs/testing/baseline/message-delivery.md
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"batch","argv":[".venv/bin/python","-m","pytest","-q","tests/im_core/test_inbound_batch.py","tests/im_core/test_inbound_batch_redis.py","tests/gateway/test_wecom_sdk_wiring.py","tests/gateway/test_mixed_frame_batch.py","tests/gateway/test_inbound_batch_failure.py","tests/gateway/test_attachment_gate.py","tests/im_connector/test_runtime_media.py","tests/im_connector/test_runtime_inbound.py","tests/im_connector/test_platform_settings_client.py","tests/agent_runtime/test_message_delivery.py"],"timeout":300}
]
```

### Description

FEAT-02、03 / R2。遵循冻结窗口和租约，登记和发布去重。多件顺序、同帧和分帧同判，尾件只计数，不追加无界下载。超限回执使用实际裁决所依据的件数上限。测试截止、重放、缺件、重入及合规下一批。保留既有交付未知核实，禁止重发或误合并独立请求。

### Checklist

- [x] 覆盖明确件数、自然指令、否定与无媒体原文执行
- [x] 验证 N、N+1、N+2、配置变更、时限、去重与拒绝恢复

### Spec Delta

```json
[]
```

### Log

- [2026-12-30] created
- [2026-12-30T02:34:33.215Z] started tests=27c68db8907e
- [2026-12-30T02:50:08.263Z] reopen: 批次中修改上限时，实测回执数值与拒绝裁决不一致，补双向回归。

### Verification

- 2026-12-30T02:45:17.701Z PASS commands=1/1 executed=1 deduped=0 elapsed=44850ms tests=27c68db8907e head=94fbe2b5bdc7 dirty=1
  - batch PASS exit=0
- 2026-12-30T02:55:44.379Z PASS commands=1/1 executed=1 deduped=0 elapsed=47932ms tests=27c68db8907e head=94fbe2b5bdc7 dirty=1
  - batch PASS exit=0

## TASK-003: 运行审计的日期、追踪与导出

- **Status**: done
- **Depends**:
- **Source**: baseline-regression-fixes.frontend.design.md#审计筛选与导出
- **Scenarios**: S-04, B-02, E-03
- **Spec-Refs**: ui/harness-ui#RULE-001, ui/harness-ui#RULE-002, ui-detail/harness-ui-detail#RULE-ui-detail-001, frontend/harness-frontend#RULE-front-001, i18n/harness-i18n#RULE-i18n-001, api/harness-api#RULE-api-001, time/harness-time#RULE-time-001, logging/harness-log#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/**, tests/frontend/test_audit*.py, tests/console_platform/test_audit_export_download.py, docs/testing/baseline/webchat-and-console.md
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"audit-contract","run":".venv/bin/python -m pytest -q tests/frontend/test_audit*.py tests/frontend/test_date_range_filter_contract.py tests/frontend/test_list_refresh_filters_contract.py tests/console_platform/test_audit_export_api.py tests/console_platform/test_audit_export_download.py","timeout":300},
  {"id":"typecheck","argv":["npm","--prefix","apps/console-platform/frontend","run","typecheck"],"timeout":180}
]
```

### Description

FEAT-04 / R3。侧栏按身份分页，拒绝失效响应。带时区日界精确到微秒，保持精确 API 端点，运行筛选禁用并解释。验证跨页原始明细与下载一致，失败重试保留条件，不放宽导出权限或改变粒度。

### Checklist

- [x] 两种追踪翻页、切换重置及双语提示
- [x] 验证本地日期边界、显式运行不可导出和同一运行多次调用明细

### Spec Delta

```json
[]
```

### Log

- [2026-12-30] created
- [2026-12-30T02:34:33.333Z] started tests=a4aa8926c8b8

### Verification

- 2026-12-30T02:42:13.203Z PASS commands=2/2 executed=2 deduped=0 elapsed=73478ms tests=a4aa8926c8b8 head=94fbe2b5bdc7 dirty=1
  - audit-contract PASS exit=0
  - typecheck PASS exit=0

## TASK-004: 运行详情保留嵌套诊断结构

- **Status**: done
- **Depends**:
- **Source**: baseline-regression-fixes.backend.design.md#诊断保护
- **Scenarios**: S-01
- **Spec-Refs**: secret/harness-secret#RULE-001, api/harness-api#RULE-007, ui-detail/harness-ui-detail#RULE-ui-detail-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/backend/src/muad_console_platform/application/run_event_view.py, tests/console_platform/test_run_event_details.py, tests/console_platform/test_execution_export_e03.py, docs/testing/baseline/agent-execution.md
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"event-details","argv":[".venv/bin/python","-m","pytest","-q","tests/console_platform/test_run_event_details.py","tests/console_platform/test_execution_export_e03.py","tests/console_platform/test_run_event_adjudication_view.py","tests/test_logging_redaction.py"],"timeout":300}
]
```

### Description

FEAT-01 / R1。事件详情复用共享脱敏并保留文本截断标志。用真实事件查询核对多行和转义层次，对照普通消息和历史预览，保持复制和导出契约。无写操作。

### Checklist

- [x] 验证未截断的外层、逐行及嵌套 JSON 与普通字段
- [x] 确认敏感字段、混合文字、截断及已有详情回归

### Spec Delta

```json
[]
```

### Log

- [2026-12-30] created
- [2026-12-30T02:34:33.452Z] started tests=28b53d59388d
- [2026-12-30T02:50:08.412Z] reopen: 在事件明细相同的嵌套样本上核对 JSON 和 ZIP 导出，简化文案脱敏。
- [2026-12-30T02:58:01.767Z] reopen: 将结构化诊断解析从超长的共享脱敏函数中独立，复核重放、详情与报告。

### Verification

- 2026-12-30T02:43:33.020Z PASS commands=1/1 executed=1 deduped=0 elapsed=79554ms tests=28b53d59388d head=94fbe2b5bdc7 dirty=1
  - event-details PASS exit=0
- 2026-12-30T02:54:46.590Z PASS commands=1/1 executed=1 deduped=0 elapsed=96989ms tests=5d0d3a3227cc head=94fbe2b5bdc7 dirty=1 tests-changed
  - event-details PASS exit=0
- 2026-12-30T02:59:53.295Z PASS commands=1/1 executed=1 deduped=0 elapsed=64787ms tests=5d0d3a3227cc head=94fbe2b5bdc7 dirty=1 tests-changed
  - event-details PASS exit=0

## TASK-005: 受限路径提示及隔离验收

- **Status**: done
- **Depends**:
- **Source**: baseline-regression-fixes.backend.design.md#证据与失败边界
- **Scenarios**: E-01, B-03
- **Spec-Refs**: artifact/harness-skill#RULE-014, artifact/harness-skill#RULE-020, artifact/harness-skill#RULE-021, memory/harness-memory#RULE-memory-005, i18n/harness-i18n#RULE-i18n-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/failures.py, config/agent-messages.yaml, tests/agent_core/test_failure_hints.py, tests/agent_runtime/test_workspace_file_tool.py, tests/e2e/test_openai_probe_contract.py, tests/acceptance/user_skill_sandbox/**, docs/testing/baseline/agent-execution.md
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"hints-isolation","argv":[".venv/bin/python","-m","pytest","-q","tests/agent_core/test_failure_hints.py","tests/agent_core/test_agent_messages.py","tests/agent_core/test_shared_workspace_data.py","tests/agent_runtime/test_workspace_file_tool.py","tests/e2e/test_openai_probe_contract.py"],"timeout":300}
]
```

### Description

FEAT-05。保持拒绝码与所有权校验，中文英文提示不拼接路径。验证存在的草稿目标与链接、共享隔离，以及合法和非法记忆整理探针。生产写入和重试策略不变，真实沙箱验收单列。

### Checklist

- [x] 验证路径错误本地化及真实文件访问拒绝
- [x] 补充隔离与记忆整理夹具证据，保留非法响应反例

### Spec Delta

```json
[]
```

### Log

- [2026-12-30] created
- [2026-12-30T02:34:33.569Z] started tests=9a48b4650fc0

### Verification

- 2026-12-30T02:45:33.383Z PASS commands=1/1 executed=1 deduped=0 elapsed=15418ms tests=9a48b4650fc0 head=94fbe2b5bdc7 dirty=1
  - hints-isolation PASS exit=0
