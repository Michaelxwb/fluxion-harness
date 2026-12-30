---
{"version":1,"requirement":"skill-usage-data-export"}
---
# 用量数据导出任务

## TASK-001: 通过授权 Skill 导出用量 Excel

- **Status**: done
- **Depends**:
- **Source**: skill-usage-data-export.design.md
- **Scenarios**: S-01, B-01, E-01
- **Spec-Refs**: api/harness-api, auth/harness-auth, artifact/harness-skill, time/harness-time, test/harness-test
- **Paths**: apps/agent-runtime/**, apps/console-platform/backend/**, packages/agent-tools/**, packages/contracts/**, skills/usage-data-export/**, tests/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "usage-export",
    "argv": ["uv", "run", "--no-sync", "pytest", "-q", "tests/console_platform/test_usage_export_workbook.py", "tests/console_internal/test_internal_usage_export.py", "tests/console_internal/test_internal_execution_export.py", "tests/console_skill/test_resolve_skills.py", "tests/agent_runtime/test_export_tools.py", "tests/console_platform/test_usage_summary_api.py", "tests/console_platform/test_usage_results_api.py", "tests/skills/test_execution_export_skill.py"],
    "timeout": 180
  }
]
```

### Checklist

- [x] 验证服务身份、指定用户授权和租户隔离。
- [x] 验证整日及精确时段的工作簿和 Run 用户消息。

### Spec Delta

```json
[]
```

### Verification

等待声明测试。
- 2026-12-30T02:53:43.083Z FAIL commands=0/1 executed=1 deduped=0 elapsed=19694ms tests=54769547f6df head=f22f3969204d dirty=1
  - usage-export FAIL exit=1
- 2026-12-30T02:54:35.105Z PASS commands=1/1 executed=1 deduped=0 elapsed=18249ms tests=54769547f6df head=f22f3969204d dirty=1
  - usage-export PASS exit=0

### Log

- [2026-12-30T02:51:14.701Z] started tests=54769547f6df
