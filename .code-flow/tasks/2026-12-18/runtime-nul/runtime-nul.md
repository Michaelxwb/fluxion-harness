---
{"version":1,"requirement":"runtime-nul"}
---
# Tasks: runtime-nul

## TASK-001: 保护工具正文和批量事件免受 NUL 写入失败影响

- **Status**: done
- **Depends**:
- **Source**: 线上 Run 4b4ed9c8 故障，用户确认直接修复
- **Scenarios**:
- **Spec-Refs**: persistence/harness-data, logging/harness-log, test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/**, apps/agent-runtime/src/muad_agent_runtime/**, tests/agent_core/test_tool_events.py, tests/agent_runtime/test_capacity_webchat_durable_deltas.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"runtime-nul","argv":[".venv/bin/python","-m","pytest","-q","tests/agent_core/test_tool_events.py","tests/agent_runtime/test_capacity_webchat_durable_deltas.py","-k","tool_events or event_batch or nul","--tb=short"],"timeout":180,"parallel":false}]
```

### Description

工具正文在外置后替换 NUL，事件入队前防护，记录脱敏诊断。

### Checklist

- [x] 保护内联正文并保留原始产物
- [x] 保护批量事件、幂等比较及异常诊断
- [x] 补充单元和 PostgreSQL 回归测试

### Spec Delta

```json
[]
```

### Log

- [2026-12-18] created
- [2026-12-18T13:24:26.865Z] started tests=91cda4dd79d3

### Verification

- 尚未执行
- 2026-12-18T13:26:14.626Z FAIL commands=0/1 executed=1 deduped=0 elapsed=2796ms tests=91cda4dd79d3 head=45ebdf3d25a8 dirty=1
  - runtime-nul FAIL exit=1
- 2026-12-18T13:26:33.479Z FAIL commands=0/1 executed=1 deduped=0 elapsed=2440ms tests=91cda4dd79d3 head=45ebdf3d25a8 dirty=1
  - runtime-nul FAIL exit=1
- 2026-12-18T13:30:19.031Z PASS commands=1/1 executed=1 deduped=0 elapsed=4115ms tests=91cda4dd79d3 head=45ebdf3d25a8 dirty=1
  - runtime-nul PASS exit=0

## TASK-002: 同步 NUL 修复后的配置清单

- **Status**: done
- **Depends**: TASK-001
- **Source**: CI backend-tests (fast)
- **Scenarios**:
- **Spec-Refs**: test/harness-test
- **Paths**: docs/configuration-inventory.csv, tests/test_configuration_inventory.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"inventory","argv":[".venv/bin/python","-m","pytest","-q","tests/test_configuration_inventory.py","--tb=short"],"timeout":120,"parallel":false}]
```

### Description

按源码更新常量和策略字段清单，保留现有分类与断言。

### Checklist

- [x] 同步清单并核对变动范围

### Spec Delta

```json
[]
```

### Log

- [2026-12-18] created
- [2026-12-18T13:59:03.522Z] started tests=fc23bbc0d722

### Verification

- 尚未执行
- 2026-12-18T13:59:16.600Z PASS commands=1/1 executed=1 deduped=0 elapsed=4821ms tests=fc23bbc0d722 head=316bd8a87b1e dirty=1
  - inventory PASS exit=0

## TASK-003: 区分终态提交唤醒和新 Run 的执行时间

- **Status**: done
- **Depends**: TASK-001
- **Source**: CI backend-tests (runtime) test_committed_terminal_wakes_the_wait_instead_of_burning_the_budget
- **Scenarios**:
- **Spec-Refs**: test/harness-test
- **Paths**: tests/agent_runtime/test_run_finalization_wait.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"wait","argv":[".venv/bin/python","-m","pytest","-q","tests/agent_runtime/test_run_finalization_wait.py","tests/test_configuration_inventory.py","--tb=short"],"timeout":120,"parallel":false}]
```

### Description

等待真实等待者就绪后提交终态，检查通知在限定时间内到达，并独立验证新请求的受理结果。

### Checklist

- [x] 只在提交后测量真实等待者被唤醒的时间
- [x] 保留真实数据库和 HTTP 请求的验证

### Spec Delta

```json
[]
```

### Log

- [2026-12-18] created
- [2026-12-18T14:00:48.174Z] started tests=8a09747e076c

### Verification

- 尚未执行
- 2026-12-18T14:01:34.223Z PASS commands=1/1 executed=1 deduped=0 elapsed=12282ms tests=8a09747e076c head=316bd8a87b1e dirty=1
  - wait PASS exit=0
