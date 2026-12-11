---
{"version":1,"requirement":"workspace-session-discovery"}
---

# 恢复交互式 workspace 平台会话查询任务

## TASK-001: 恢复无参 workspace 会话查询和同一 Run 的入口纠正

- **Status**: done
- **Depends**:
- **Source**: workspace-session-discovery.design.md#3-实现路径
- **Scenarios**: S-01, S-02, E-01, E-02, B-01, B-02
- **Spec-Refs**: platform/harness-project-platform#RULE-001, platform/harness-project-platform#RULE-002, platform/harness-project-platform#RULE-003, artifact/harness-skill#RULE-009, secret/harness-secret#RULE-001, secret/harness-secret#RULE-002, secret/harness-secret#RULE-003, snapshot/harness-snapshot#RULE-003, snapshot/harness-snapshot#RULE-007, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, packages/agent-core/src/muad_agent_core/sandbox/workspace_shell.py, packages/platform-sdk/src/muad_platform_sdk/skill_access.py, packages/platform-sdk/src/muad_platform_sdk/skill_bridge.py, tests/platform_sdk/test_skill_bridge.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/agent_runtime/test_skill_tools.py, tests/acceptance/user_skill_sandbox/session_support.py, .code-flow/specs/platform/harness-project-platform.md
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "workspace-session-discovery",
    "argv": [
      "uv", "run", "--extra", "dev", "python", "-m", "pytest", "-q", "--tb=short",
      "tests/platform_sdk/test_skill_bridge.py",
      "tests/agent_runtime/test_workspace_shell_tool.py",
      "tests/agent_runtime/test_skill_tools.py"
    ],
    "env": {"MUAD_ACCEPTANCE_SHARED_DB": "0"},
    "timeout": 300
  }
]
```

### Description

用户询问“列一下我的平台 session”时，现有 workspace CLI 按当前 Run 的权限返回逐平台实际状态。列表授权只进入交互式 workspace 的查询操作。误用 `load_skill` 或 `execute(target="skill")` 时，Runtime 在原调用派发前给出正确的 workspace 参数，供模型在同一次 Run 内使用现有工具循环继续查询。

测试沿用真实 CLI 子进程、Unix socket、受控 HTTP 平台和隔离 Redis 的集成链路。脚本模型固定生成一次错误调用和一次正确调用，验证 Runtime 授权、回执和同一 Run 的续行。真实模型的首条回复按场景文档人工验收。

### Checklist

- [x] 按受信 Run 身份和调用 ID 装配无参 workspace 的查询回调。broker 按明确列表操作调用回调，拒绝混合操作。普通命令无需查询目录或装配额外的出网调用。
- [x] 从 Console 目录筛出有查询资格的会话平台，用临时显式范围复用 `collect_batch()` 和现有出网审计。覆盖成功、部分失败、空列表、目录故障、权限撤销及预算中断。
- [x] 验证列表结果仅返回状态信息。空范围 `get-state`、`refresh` 与旧式 `get-state --skill-name` 被拒绝，空声明 Skill 与显式 MSSP 路径通过各自的边界回归。
- [x] 修正 `execute` 工具描述及精确误用 `session-manager` 的回执。验证模型同一 Run 更正调用、普通未知 Skill 和 workspace 不可用三种路径。
- [x] 根据实现结果把下方正反例写入平台 Spec 的 `## Conventions`，规则正文由归档应用 Spec Delta。
- [x] 使用隔离测试数据存储执行声明测试，通过 `code-flow task finish` 记录结果，并核对关键集成用例实际执行。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "platform/harness-project-platform",
    "rule": "交互式 workspace 省略 platforms 时，宿主仅允许 session-manager list-platforms 根据受信 Run 的租户和用户查询获授权平台的实际会话状态。自动发现的范围只用于本次状态查询。获取或刷新会话须使用显式授权范围，Skill 的平台访问以 manifest 声明为上界。",
    "evidence": "workspace-session-discovery.design.md 第 2、3 节及 TASK-001 声明的 Runtime 和平台 SDK 回归。"
  }
]
```

### Spec Conventions 示例

- ✅ 在交互式 workspace 省略 `platforms` 运行 `session-manager list-platforms`，只返回当前用户有权查询的平台状态。
- ❌ 把自动发现的平台范围交给 `get-state`、`refresh` 或空声明 Skill 使用。

### Log

- [2026-12-12] 按设计和人工验收场景建立实施任务。
- [2026-12-11T16:08:17.162Z] started tests=51f83cf2e872

### Verification

- 尚未执行。
- 2026-12-11T16:14:08.302Z FAIL commands=0/1 executed=1 deduped=0 elapsed=16738ms tests=51f83cf2e872 head=5ca365a0d43b dirty=1
  - workspace-session-discovery FAIL exit=1
- 2026-12-11T16:16:55.694Z PASS commands=1/1 executed=1 deduped=0 elapsed=14931ms tests=51f83cf2e872 head=5ca365a0d43b dirty=1
  - workspace-session-discovery PASS exit=0
## TASK-002: Agent 回复使用执行时区并支持精确换算

- **Status**: done
- **Depends**: TASK-001
- **Source**: workspace-session-discovery.design.md#6-agent-回复时区补充设计
- **Scenarios**: S-03, E-03
- **Spec-Refs**: time/harness-time#RULE-time-001, snapshot/harness-snapshot#RULE-snapshot-001, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/time_tools.py, packages/agent-core/src/muad_agent_core/prompt/builder.py, packages/agent-core/src/muad_agent_core/agent/runner.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, tests/agent_runtime/test_time_tools.py, tests/agent_core/test_prompt_builder.py, tests/agent_core/test_runner.py, tests/agent_runtime/test_execution_defaults_settings.py, tests/agent_worker/test_scheduled_agent_turn.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[{"id":"reply-timezone","argv":["uv","run","--extra","dev","python","-m","pytest","-q","--tb=short","tests/agent_runtime/test_time_tools.py","tests/agent_core/test_prompt_builder.py","tests/agent_core/test_runner.py","tests/agent_runtime/test_execution_defaults_settings.py","tests/agent_worker/test_scheduled_agent_turn.py","tests/agent_worker/test_scheduled_agent_turn_e2e.py"],"env":{"MUAD_ACCEPTANCE_SHARED_DB":"0"},"timeout":300}]
```

### Description

将冻结执行时区传给共享提示词；扩展现有时间工具安全换算带 offset 的时间，尊重工具授权与用户指定时区。

### Checklist

- [x] 实现交互 Run 与定时 Agent 时区提示及确定性时间换算。
- [x] 编写换算、错误、提示与各宿主时区传递测试。

### Spec Delta

```json
[{"id":"DELTA-001","op":"add","target":"time/harness-time","rule":"Agent 回复时间默认采用执行冻结的时区并标注时区，用户明确指定时区优先；带 offset 的输入可按 IANA 时区确定性换算，来源时区未知时不得猜测。","evidence":"workspace-session-discovery.design.md 第 6 节及 TASK-002 测试。"}]
```

### Log

- [2026-12-12] 补充时区展示和换算需求。
- [2026-12-11T16:40:15.506Z] started tests=bfa348d62cf9

### Verification

- 尚未执行。
- 2026-12-11T16:41:16.487Z PASS commands=1/1 executed=1 deduped=0 elapsed=6866ms tests=a6899420f082 head=5ca365a0d43b dirty=1 tests-changed
  - reply-timezone PASS exit=0
