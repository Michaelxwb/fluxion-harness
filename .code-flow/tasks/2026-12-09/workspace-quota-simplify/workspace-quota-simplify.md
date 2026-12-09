---
{"version":1,"requirement":"workspace-quota-simplify"}
---
# Tasks: workspace-quota-simplify

> 本需求是对已合入 `workspace-quota-recovery` 的功能做减法：删除管理页/HTTP 接口/深链/固定命令/清单表，保留 workspace shell，新增提前告警与对话式维护 Run，并把平台消息/接口 `msg` 收敛到默认语言。

## TASK-001: 删除旧工作区管理面、固定命令与清单表

- **Status**: done
- **Depends**:
- **Source**: workspace-quota-simplify.backend.design.md#3.6、workspace-quota-simplify.frontend.design.md#3.3
- **Scenarios**: B-04
- **Spec-Refs**: api/harness-api, im/harness-im, frontend/harness-frontend, persistence/harness-data, i18n/harness-i18n
- **Paths**: apps/agent-runtime/**, apps/im-gateway/**, apps/console-platform/frontend/**, packages/contracts/src/muad_contracts/workspace_recovery.py, packages/common/src/muad_common/settings.py, migrations/versions/0067_workspace_cleanup_plan.py, .env.example, docs/configuration-inventory.csv, tests/**
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "workspace-simplify-removal",
    "argv": ["uv", "run", "pytest", "-q", "tests/contracts/test_workspace_simplification_contract.py", "tests/common/test_workspace_policy.py", "tests/acceptance/user_skill_sandbox/test_workspace_store.py"],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

按设计 §3.6 删除旧管理面：

- Runtime：`workspace_actions.py`、`workspace_cleanup.py`、`workspace_conversation.py`、`infrastructure/workspace_files.py`、`infrastructure/workspace_recovery.py`、`infrastructure/models/workspace_cleanup.py`、`0067_workspace_cleanup_plan.py`。
- `contracts/workspace_recovery.py`、`webchat_history.py` 的 workspace 端点、`executor.py` 的 `WorkspaceRecoveryExecutor`/`parse_recovery` 分支。
- Gateway：workspace 路由、`WebchatResourceService.workspace_action`、`RuntimeClient.workspace_action`。
- 前端：`WorkspaceRecovery.tsx`、`workspaceRecovery.ts`、ChatPage 的 `WorkspaceRecovery`/`workspaceConversation`、`chat.space.*` 文案与前端测试。
- 设置：删除 `workspace_management_url`、`.env.example` 项，重建配置盘点。
- 测试：删除只覆盖旧管理面的测试文件；新增 `tests/contracts/test_workspace_simplification_contract.py` 作为删除守卫（检查旧模块/路由/文案/设置不存在）。

### Checklist

- [x] 旧管理页/HTTP 接口/深链/固定命令/清单表/migration 全部删除。
- [x] `WorkspaceStore`、workspace shell、`refresh_usage` 仍保留。
- [x] 旧测试删除；删除守卫通过。
- [x] `ruff`/类型检查无新增问题。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T13:47:11.419Z] started tests=1230be1355ad

### Verification

- 尚未执行
- 2026-12-09T13:49:35.897Z PASS commands=1/1 executed=1 deduped=0 elapsed=5500ms tests=1230be1355ad head=6b87d4ebfbf7 dirty=1
  - workspace-simplify-removal PASS exit=0
## TASK-002: 配额告警、维护 Run 准入与模型直接清理

- **Status**: done
- **Depends**: TASK-001
- **Source**: workspace-quota-simplify.backend.design.md#3.2、#3.4、#3.5
- **Scenarios**: S-01, S-02, B-01, B-02, B-03, E-01, E-02, E-04
- **Spec-Refs**: worker/harness-worker, snapshot/harness-snapshot, im/harness-im, i18n/harness-i18n
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/workspace.py, packages/agent-core/src/muad_agent_core/sandbox/workspace_shell.py, packages/agent-core/src/muad_agent_core/prompt/builder.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/workspace_shell.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, config/agent-messages.yaml, config/api-messages.yaml, tests/agent_core/test_workspace_quota_warning.py, tests/agent_runtime/test_workspace_maintenance.py, tests/agent_runtime/test_workspace_shell_tool.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "workspace-quota-maintenance",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_core/test_workspace_quota_warning.py", "tests/agent_runtime/test_workspace_maintenance.py", "tests/agent_runtime/test_workspace_shell_tool.py"],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

- `WorkspaceStore._ensure_quota` 在已有 `workspace_usage`/`user_usage` 读取上计算 80% 告警（不新增查询/扫描/轮询），把结构化告警放进 `WorkspaceLease`。
- `WorkspaceStore.acquire` 增加 `quota_exempt`；仅维护 Run 传入，跳过配额准入但保留租约/ACTIVE/目录/符号链接校验。
- `WorkspaceShellRequest`/`WorkspaceShellResult`/`WorkspaceShellContext` 透传 `quota_exempt`、`locale`、`quota_warning`；`WorkspaceShellRunner` 释放时沿用 `refresh_usage`。
- `default_executor_factory` 删除旧的固定命令分派；只识别 `清理`/`清理工作区`/`clean`/`clean up workspace`，仅交互用户消息置 `ExecutorRequest.workspace_maintenance=True`；在 prompt 中加入平台维护提示（先列目录、向用户确认、只操作工作区、不执行普通任务）。
- `WorkspaceQuotaExceeded` 去掉中文硬编码提示，保留结构化字段；工具层/最终提示用默认语言渲染用量/上限/原因，并返回可读的“回复清理/清理工作区”。
- 不新增页面/HTTP 接口/清单表/parser；不改变普通任务的配额语义。

### Checklist

- [x] 80% 告警只复用已有读取，79% 不告警，普通任务不被阻塞。
- [x] 四个配额维度超额提示准确；触发词仅对交互消息生效。
- [x] 维护 Run 在超额时取得 lease；普通/定时任务仍被拒绝。
- [x] 模型可通过现有 workspace shell 查看/确认/删除；释放时刷新用量。
- [x] 平台提示/错误使用默认语言；Agent 正文不额外约束。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T13:55:08.366Z] started tests=9a403ec92b83

### Verification

- 尚未执行
- 2026-12-09T13:55:16.921Z PASS commands=1/1 executed=1 deduped=0 elapsed=4498ms tests=9a403ec92b83 head=60ba90191c37 dirty=1
  - workspace-quota-maintenance PASS exit=0
## TASK-003: 平台消息与接口默认语言（Console / WebChat）

- **Status**: done
- **Depends**: TASK-001
- **Source**: workspace-quota-simplify.frontend.design.md#3.5、workspace-quota-simplify.backend.design.md#3.4
- **Scenarios**: S-05, S-06, E-03
- **Spec-Refs**: i18n/harness-i18n, api/harness-api, frontend/harness-frontend, im/harness-im
- **Paths**: apps/console-platform/backend/src/muad_console_platform/api/auth.py, apps/console-platform/backend/src/muad_console_platform/application/auth_service.py, apps/console-platform/backend/src/muad_console_platform/application/chat_auth_service.py, packages/contracts/src/muad_contracts/webchat.py, apps/console-platform/frontend/src/api/**, apps/console-platform/frontend/src/auth/**, apps/console-platform/frontend/src/modules/webchat/**, apps/console-platform/frontend/src/modules/settings/**, apps/im-gateway/src/muad_im_gateway/api/webchat.py, apps/im-gateway/src/muad_im_gateway/application/reply_locale.py, tests/console_platform/test_auth_default_locale.py, tests/frontend/test_api_default_locale.py, tests/gateway/test_capacity_webchat_webchat_resource_api.py, tests/frontend/test_capacity_webchat_chat_transport.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "api-default-locale",
    "argv": ["uv", "run", "pytest", "-q", "tests/console_platform/test_auth_default_locale.py", "tests/frontend/test_api_default_locale.py", "tests/gateway/test_capacity_webchat_webchat_resource_api.py", "tests/frontend/test_capacity_webchat_chat_transport.py"],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

- Console 登录与 `/auth/me` 响应提供 `default_locale`（租户平台设置）；不新增每请求查库。
- WebChat 会话/入口提供默认语言（入口已有 `reply_locale`）；聊天提交/上传保持现有 `X-Locale`。
- 前端共享 `apiLocale` 由登录/会话/入口写入；`api` 拦截器改用它填 `X-Locale`；页面 i18n 继续使用页面语言。
- `webchat.py` 入口列表的 `reply_locale` 获取失败时回落到最近值/目录默认并留 warning，不阻断入口列表。
- 页面不新增 UI；Agent 正文语言不变。

### Checklist

- [x] Console 普通请求的 `X-Locale`/`msg` 使用租户默认语言。
- [x] WebChat 聊天/普通请求的 `X-Locale`/`msg` 使用入口默认语言。
- [x] 页面 UI 仍跟随右上角语言。
- [x] 默认语言读取失败有回落与 warning，不阻断页面/发送。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T14:03:56.041Z] started tests=db6f5dadefa5

### Verification

- 尚未执行
- 2026-12-09T14:04:23.050Z PASS commands=1/1 executed=1 deduped=0 elapsed=26845ms tests=db6f5dadefa5 head=397de4846174 dirty=1
  - api-default-locale PASS exit=0
## TASK-004: 真实工作区维护 Run 清理与刷新验收

- **Status**: done
- **Depends**: TASK-002
- **Source**: workspace-quota-simplify.backend.design.md#3.2、#3.5
- **Scenarios**: S-02, S-03, S-04, E-04
- **Spec-Refs**: test/harness-test, worker/harness-worker
- **Paths**: tests/acceptance/user_skill_sandbox/test_workspace_cleanup_dialogue.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "workspace-cleanup-dialogue",
    "argv": ["uv", "run", "pytest", "-q", "tests/acceptance/user_skill_sandbox/test_workspace_cleanup_dialogue.py"],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

用真实临时工作区、隔离数据库和现有 `WorkspaceStore`/`WorkspaceShellRunner` 验证：

- 工作区超额时，普通 acquire 被拒；`quota_exempt=True` 的维护执行可取得 lease。
- 维护执行删除选定文件；释放时 `refresh_usage` 写回；下一次普通 acquire 通过。
- 管理员外部删除、准入记录仍旧值时，维护执行刷新可校正。
- 扫描/回写失败时保留原记录，不写部分值；不涉及管理页/HTTP 接口/清单表。

### Checklist

- [x] 超额普通 acquire 拒绝；维护 acquire 通过。
- [x] 只删除选定文件；刷新后用量准确；下一次普通 acquire 通过。
- [x] 外部删除后维护刷新校正；扫描失败保留原记录。
- [x] 无管理页/旧命令/清单依赖。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T14:05:57.982Z] started tests=a6a79fb2ab6a

### Verification

- 尚未执行
- 2026-12-09T14:06:02.901Z PASS commands=1/1 executed=1 deduped=0 elapsed=4809ms tests=a6a79fb2ab6a head=13d98f3a4bb4 dirty=1
  - workspace-cleanup-dialogue PASS exit=0

## TASK-005: 清理旧管理提示文案与守卫

- **Status**: done
- **Depends**: TASK-004
- **Source**: workspace-quota-simplify.backend.design.md#3.4、workspace-quota-simplify.frontend.design.md#3.5
- **Scenarios**: S-02, B-04
- **Spec-Refs**: api/harness-api, im/harness-im, i18n/harness-i18n
- **Paths**: config/api-messages.yaml, tests/contracts/test_workspace_simplification_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "workspace-quota-catalog",
    "argv": ["uv", "run", "pytest", "-q", "tests/contracts/test_workspace_simplification_contract.py", "tests/agent_core/test_failure_hints.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

删除已不存在的“管理工作区/重新统计用量”配额提示，改为回复“清理工作区”；删除守卫同时检查目录中没有旧管理入口文案。

### Checklist

- [x] 配额目录不再出现管理工作区/重新统计用量。
- [x] 默认语言提示指向“清理工作区”/“clean up workspace”。
- [x] 守卫测试通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T14:07:03.136Z] started tests=0e4ff01beba3

### Verification

- 尚未执行
- 2026-12-09T14:07:06.420Z PASS commands=1/1 executed=1 deduped=0 elapsed=3165ms tests=0e4ff01beba3 head=e278c13faab7 dirty=1
  - workspace-quota-catalog PASS exit=0
