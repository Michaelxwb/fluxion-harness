---
{"version":1,"requirement":"workspace-quota-recovery"}
---
# 工作区超额后的对话式清理与恢复

下列专项测试文件随对应实现新增，已有工作区策略回归一并执行。

## TASK-001: 独立重算并校正准入记录

- **Status**: done
- **Depends**:
- **Source**: workspace-quota-recovery.backend.design.md#删除、重算与准入一致性
- **Scenarios**: S-02, E-02, B-02
- **Spec-Refs**: persistence/harness-data, worker/harness-worker, test/harness-test
- **Paths**: packages/agent-core/**, apps/agent-runtime/**, apps/agent-worker/**, tests/acceptance/user_skill_sandbox/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/acceptance/user_skill_sandbox/test_workspace_recount.py",
      "tests/common/test_workspace_policy.py"
    ]
  }
]
```

### Description

超额时独立重算。协调两种执行端及维护流程的工作区锁，检查挂载和有效租约，在同一事务写回精确逻辑字节与文件数，重新聚合用户用量并判断准入。

### Checklist

- [x] 外部删除后以旧记录重现拒绝；重算后走正常租约获取成功。
- [x] 覆盖用户总量、文件数、等于限额、扫描中断及并发租约。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T02:40:56.877Z] started tests=f7d6d40fd358

### Verification

- 尚未执行
- 2026-12-09T02:49:04.067Z PASS commands=1/1 executed=1 deduped=0 elapsed=45194ms tests=f7d6d40fd358 head=9be595a82002 dirty=1
  - regression PASS exit=0
## TASK-002: 预览、确认删除与失败恢复

- **Status**: done
- **Depends**: TASK-001
- **Source**: workspace-quota-recovery.backend.design.md#拟增接口及状态
- **Scenarios**: S-01, E-01, B-01, B-02
- **Spec-Refs**: api/harness-api, auth/harness-auth, persistence/harness-data
- **Paths**: apps/agent-runtime/**, packages/agent-core/**, packages/contracts/**, migrations/**, tests/agent_runtime/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_runtime/test_workspace_cleanup_confirmation.py"
    ]
  }
]
```

### Description

实现归属校验、目录列表、清单持久化与迁移、确认及取消；分别持久化删除结果与重算状态。

### Checklist

- [x] 覆盖自建目录、路径越界、文件被替换、过期清单及并发重复确认。
- [x] 模拟删除成功而统计回写失败，重启后独立刷新，保留逐项结果。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T02:49:39.158Z] started tests=2f2d47800884

### Verification

- 尚未执行
- 2026-12-09T02:52:41.328Z PASS commands=1/1 executed=1 deduped=0 elapsed=50481ms tests=2f2d47800884 head=9be595a82002 dirty=1
  - regression PASS exit=0
## TASK-003: 两渠道会话恢复命令与错误反馈

- **Status**: done
- **Depends**: TASK-002
- **Source**: workspace-quota-recovery.backend.design.md#请求与身份
- **Scenarios**: S-01, S-02, E-03, B-01, B-02
- **Spec-Refs**: im/harness-im, auth/harness-auth, artifact/harness-skill
- **Paths**: apps/im-gateway/**, apps/im-connector/**, apps/agent-runtime/**, apps/agent-worker/**, apps/console-platform/backend/**, packages/contracts/**, tests/gateway/**, tests/im_connector/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/gateway/test_workspace_recovery_conversation.py",
      "tests/im_connector/test_workspace_recovery_wecom.py"
    ]
  }
]
```

### Description

贯通两个执行端的配额原因；在 WebChat 和企业微信解析自然语言意图，对待确认清单按身份、会话和版本授权。提供管理页鉴权上下文及单独刷新、显式重试动作。

### Checklist

- [x] 覆盖主动清理、Bot 提议、缩小范围、取消、企业微信链接转发与原会话重试。
- [x] 验证渠道附件过大触发重新分包提示，确认清理不会重放业务操作。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T02:52:53.953Z] started tests=819df0d060cd

### Verification

- 尚未执行
- 2026-12-09T02:59:56.772Z PASS commands=1/1 executed=1 deduped=0 elapsed=45064ms tests=819df0d060cd head=9be595a82002 dirty=1
  - regression PASS exit=0
## TASK-004: 空间管理视图与原会话操作

- **Status**: done
- **Depends**: TASK-003
- **Source**: workspace-quota-recovery.frontend.design.md#组件及数据契约
- **Scenarios**: S-01, S-02, E-01, E-02, E-03, B-01, B-02
- **Spec-Refs**: frontend/harness-frontend, ui/harness-ui, i18n/harness-i18n
- **Paths**: apps/console-platform/frontend/**, tests/frontend/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/frontend/test_workspace_recovery_ui.py"
    ]
  },
  {
    "id": "typecheck",
    "cwd": "apps/console-platform/frontend",
    "argv": [
      "npm",
      "run",
      "typecheck"
    ]
  }
]
```

### Description

实现 WebChat 与企业微信移动端管理入口、目录浏览、确认清单、删除结果、独立刷新和原会话重试。

### Checklist

- [x] 展示容量或文件数的具体限制、实际前后用量和待刷新状态。
- [x] 切换会话忽略迟到响应，返回时保留上下文，取消和重复确认可验证。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T03:00:09.815Z] started tests=c91e5d4b233e

### Verification

- 尚未执行
- 2026-12-09T03:06:03.952Z PASS commands=2/2 executed=2 deduped=0 elapsed=53732ms tests=c91e5d4b233e head=9be595a82002 dirty=1
  - regression PASS exit=0
  - typecheck PASS exit=0
## TASK-005: 验证原会话实际恢复执行

- **Status**: done
- **Depends**: TASK-004
- **Source**: workspace-quota-recovery.backend.design.md#验证与交付依赖
- **Scenarios**: S-01, S-02, E-01, E-02, E-03
- **Spec-Refs**: test/harness-test, im/harness-im
- **Paths**: tests/acceptance/user_skill_sandbox/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "regression",
    "argv": [
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/acceptance/user_skill_sandbox/test_workspace_recovery_execution.py"
    ]
  }
]
```

### Description

用真实临时工作区和隔离数据库连接消息处理、重算和原会话执行，记录接口和文件结果；人工渠道验收按 scenarios 单独执行。

### Checklist

- [x] 覆盖自行删除及管理员已删两条路径，断言同会话轻量 execute 实际返回路径。
- [x] 统计失败后只重试统计；用户总配额仍超限时验证执行继续被拒。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T03:06:28.756Z] started tests=2b84d615f9ac

### Verification

- 尚未执行
- 2026-12-09T03:08:40.980Z PASS commands=1/1 executed=1 deduped=0 elapsed=46846ms tests=2b84d615f9ac head=9be595a82002 dirty=1
  - regression PASS exit=0
