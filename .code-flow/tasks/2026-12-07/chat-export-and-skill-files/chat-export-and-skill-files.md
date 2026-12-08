---
{"version":1,"requirement":"chat-export-and-skill-files"}
---
# Tasks: chat-export-and-skill-files

## TASK-001: agent-tools 最小骨架与导出 ports

- **Status**: done
- **Depends**:
- **Source**: `.code-flow/tasks/2026-12-07/chat-export-and-skill-files/chat-export-and-skill-files.backend.design.md#2 调用链`, `#5.4 交付`
- **Scenarios**: S-01, S-03
- **Spec-Refs**: arch/harness-arch, artifact/harness-skill
- **Paths**: packages/agent-tools, apps/agent-runtime/src/muad_agent_runtime/application/export_ports.py, pyproject.toml, tests/architecture/test_agent_tools_boundaries.py, tests/agent_runtime/test_export_ports.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "package-and-ports",
    "argv": ["uv", "run", "pytest", "-q", "tests/architecture/test_agent_tools_boundaries.py", "tests/agent_runtime/test_export_ports.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

建立 `packages/agent-tools`（`muad_agent_tools`）最小垂直切片：只放导出所需的 ports 和 Runtime adapter，不搬现有工具、不注册导出工具。`agent-tools` 不得 import app 模块、SQLAlchemy/FastAPI/Redis/httpx 或抽取库；Runtime adapter 负责包装现有服务。

### Checklist

- [x] 新增 workspace package `packages/agent-tools`、`pyproject.toml`、根 workspace 与 runtime/worker 依赖
- [x] `ports.py` 定义 `ConsoleExportPort`、`ExecutionLookupPort`、`ArtifactWritePort`、`DeliveryPort`、`SkillCatalogPort`、`DraftPort`
- [x] Runtime adapter 实现 `ArtifactWritePort`、`ExecutionLookupPort`、`SkillCatalogPort`、`DraftPort`；`DeliveryPort` 只定义协议，adapter 在 TASK-002；`ConsoleExportPort` adapter 在 TASK-003
- [x] 架构测试断言 package 不 import app/IO 模块，import 方向单向
- [x] 端口行为测试用 fake adapter 验证调用/返回形状，不启动真实 DB
- [x] 不注册任何工具、不改现有工具行为

### Spec Delta

```json
[]
```

### Log

- [2026-12-08] created
- [2026-12-08T02:41:55.605Z] started tests=c7a22f17c746

### Verification

- 尚未执行
- 2026-12-08T02:48:17.603Z PASS commands=1/1 executed=1 deduped=0 elapsed=6301ms tests=c7a22f17c746 head=ef81725469f6 dirty=1
  - package-and-ports PASS exit=0
## TASK-002: 交付收据与 deliver_registered

- **Status**: done
- **Depends**: TASK-001
- **Source**: `.code-flow/tasks/2026-12-07/chat-export-and-skill-files/chat-export-and-skill-files.backend.design.md#5.4 交付`
- **Scenarios**: E-05, B-02
- **Spec-Refs**: im/harness-im, artifact/harness-skill
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, apps/agent-runtime/src/muad_agent_runtime/application/export_ports.py, tests/agent_runtime/test_export_delivery.py, tests/agent_runtime/test_attachment_tools.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-receipt",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_runtime/test_export_delivery.py", "tests/agent_runtime/test_attachment_tools.py", "-k", "deliver or export"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

从 `AttachmentToolSet` 抽取公共 `deliver_registered(row)`，返回 `DeliveryReceipt`（`DELIVERED`/`DEGRADED`/`FAILED`/`UNCONFIRMED`），供导出工具和现有 `deliver_artifact` 共用。现有 `deliver_artifact` 的工具结果文案、`ToolResult.outcome`、路径模式、站内发布和 Gateway 行为必须不变。

### Checklist

- [x] 新增 `DeliveryReceipt` 与 `deliver_registered`
- [x] `deliver_artifact` 改为调用同一实现，文案/outcome 逐字保持
- [x] Runtime `DeliveryPort` adapter 调用 `deliver_registered`，返回 `DeliveryReceipt`
- [x] 测试覆盖 DELIVERED/DEGRADED/FAILED/UNCONFIRMED
- [x] 测试覆盖同一 artifact 重复交付不重复发送
- [x] 不引入新交付通道、不改 Gateway 契约

### Spec Delta

```json
[]
```

### Log

- [2026-12-08] created
- [2026-12-08T02:48:35.207Z] started tests=d32ef82c7c6f

### Verification

- 尚未执行
- 2026-12-08T02:51:53.028Z FAIL commands=0/1 executed=1 deduped=0 elapsed=12032ms tests=d32ef82c7c6f head=26a7febe3aa5 dirty=1
  - delivery-receipt FAIL exit=1
- 2026-12-08T02:52:18.935Z FAIL commands=0/1 executed=1 deduped=0 elapsed=12261ms tests=d32ef82c7c6f head=26a7febe3aa5 dirty=1
  - delivery-receipt FAIL exit=1
- 2026-12-08T02:52:51.339Z PASS commands=1/1 executed=1 deduped=0 elapsed=12239ms tests=d32ef82c7c6f head=26a7febe3aa5 dirty=1
  - delivery-receipt PASS exit=0
## TASK-003: Console 内部执行导出端点与 Runtime 客户端

- **Status**: done
- **Depends**: TASK-001
- **Source**: `.code-flow/tasks/2026-12-07/chat-export-and-skill-files/chat-export-and-skill-files.backend.design.md#4.1 Console 内部端点`, `#4.2 Runtime 客户端`
- **Scenarios**: E-04, B-01
- **Spec-Refs**: api/harness-api, im/harness-im
- **Paths**: apps/console-platform/backend/src/muad_console_platform/api/internal_runtime.py, apps/console-platform/backend/src/muad_console_platform/api/execution_export.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_render.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_service.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/execution_export_repository.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/console_client.py, tests/console_internal/test_internal_execution_export.py, tests/agent_runtime/test_console_export_client.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "internal-export-api",
    "argv": ["uv", "run", "pytest", "-q", "tests/console_internal/test_internal_execution_export.py", "tests/agent_runtime/test_console_export_client.py", "tests/console_platform/test_execution_export_render.py", "tests/console_platform/test_execution_export_business_fields.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

新增 `GET /internal/runtime/runs/{run_id}/export` 与 `GET /internal/runtime/tasks/{task_id}/export`：服务身份 + `X-Tenant-Id`，不使用 `AdminAccount`，复用 `ExecutionExportService`。响应增加 `X-Export-Filename`，保留现有截断/完整/事件数头。Runtime 新增 `ConsoleExecutionExportClient` 和 `ConsoleExportPort` adapter。

### Checklist

- [x] Console 两个内部端点：服务身份、HeaderTenantId、无 AdminAccount、复用 `ExecutionExportService`
- [x] `execution_export_response` 增加 `X-Export-Filename`，公开端点保持兼容
- [x] E2E B-01：事件截断只认 `max_events`；不再按 `len/2` 二次裁剪；`truncated`/`complete`/`event_count`/`omitted_events`/`total_events` 从最终渲染结果计算
- [x] 非法格式/跨租户/不存在按现有错误处理
- [x] Runtime `ConsoleExecutionExportClient` 读取 bytes、Content-Type、X-Export-*，带服务身份/tenant/locale/trace
- [x] `ConsoleExportPort` adapter 只做委托，不新增 I/O
- [x] 测试覆盖鉴权、跨租户、zip/json、headers、客户端错误映射

### Spec Delta

```json
[]
```

### Log

- [2026-12-08] created
- [2026-12-08T02:53:02.047Z] started tests=bf205f8379bc
- [2026-12-08T03:57:04.709Z] reopen: E2E B-01: truncation flags must match rendered package
- [2026-12-08T05:25:54.669Z] reopen: E2E B-01: remove arbitrary timeline truncation and expose omitted totals

### Verification

- 尚未执行
- 2026-12-08T02:56:20.285Z FAIL commands=0/1 executed=1 deduped=0 elapsed=6201ms tests=bf205f8379bc head=7234fa198ebb dirty=1
  - internal-export-api FAIL exit=1
- 2026-12-08T02:56:45.055Z FAIL commands=0/1 executed=1 deduped=0 elapsed=7187ms tests=bf205f8379bc head=7234fa198ebb dirty=1
  - internal-export-api FAIL exit=1
- 2026-12-08T02:57:23.709Z PASS commands=1/1 executed=1 deduped=0 elapsed=6671ms tests=bf205f8379bc head=7234fa198ebb dirty=1
  - internal-export-api PASS exit=0
- 2026-12-08T03:58:10.029Z PASS commands=1/1 executed=1 deduped=0 elapsed=7001ms tests=bf205f8379bc head=f1e66cb69083 dirty=1
  - internal-export-api PASS exit=0
- 2026-12-08T05:34:05.537Z PASS commands=1/1 executed=1 deduped=0 elapsed=11075ms tests=3ce54655cb03 head=8440ff3c1d61 dirty=1 tests-changed
  - internal-export-api PASS exit=0
## TASK-004: execution-export Skill 与 export_execution_record

- **Status**: done
- **Depends**: TASK-002, TASK-003
- **Source**: `.code-flow/tasks/2026-12-07/chat-export-and-skill-files/chat-export-and-skill-files.backend.design.md#3 授权与工具注册`, `#4.3 工具契约`, `#4.4 默认 Run 查询落点`
- **Scenarios**: S-01, S-02, E-01, E-02, E-03, B-01, B-02
- **Spec-Refs**: snapshot/harness-snapshot, im/harness-im, artifact/harness-skill
- **Paths**: skills/execution-export, packages/agent-tools/src/muad_agent_tools/runtime/exports.py, packages/agent-tools/src/muad_agent_tools/ports.py, apps/agent-runtime/src/muad_agent_runtime/application/export_ports.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, tests/agent_runtime/test_export_tools.py, tests/agent_runtime/test_export_ports.py, tests/skills/test_execution_export_skill.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "execution-export-tool",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_runtime/test_export_tools.py", "tests/agent_runtime/test_export_ports.py", "tests/skills/test_execution_export_skill.py", "tests/architecture/test_capacity_webchat_worker_console_metrics.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

新增纯指令 Skill `skills/execution-export`（无 entrypoint）和 `export_execution_record`：只在 Run 快照包含该 Skill key 时注册；支持 `kind=run|task`、`outcome=any|failed|completed|cancelled`、`format=zip|json`；默认 Run 查当前会话最近终态，Task 必须给 execution ID；复用 Console 内部端点，登记一个 artifact，走 `DeliveryPort`，不返回链接。

### Checklist

- [x] 新增 `execution-export` Skill 包与说明，无脚本、无 entrypoint
- [x] `export_execution_record` 只在快照包含通过 Console 授权解析的正式 Skill 时注册
- [x] `outcome` 默认 any；failed/completed/cancelled 只选对应 Run；无匹配返回 `EXPORT_TARGET_REQUIRED`
- [x] Task 缺 execution ID 返回校验错误；Skill 指令先 `list_tasks`/`get_task`
- [x] Console 调用使用冻结 locale；截断/完整/事件数如实返回
- [x] 一个 artifact；同 Run 同 `(kind, execution_id, format)` 复用；不重复交付
- [x] E2E B-02：逻辑路径 `find` 命中复用，未命中才 `save`；不新增进程内 singleflight，执行所有权保证同 Run 串行
- [x] `DEGRADED`/`FAILED`/`UNCONFIRMED` 保留 artifact，不回退链接
- [x] 测试覆盖授权、默认 Run、outcome、Task ID、截断、重复、交付状态

### Spec Delta

```json
[]
```

### Log

- [2026-12-08] created
- [2026-12-08T03:01:28.842Z] started tests=91132084ae08
- [2026-12-08T03:58:18.615Z] reopen: E2E B-02: same-run export must reuse one artifact
- [2026-12-08T05:39:33.464Z] reopen: B-02: dedupe by logical path, not volatile content checksum

### Verification

- 尚未执行
- 2026-12-08T03:01:36.181Z PASS commands=1/1 executed=1 deduped=0 elapsed=7225ms tests=91132084ae08 head=e92ff7a745c4 dirty=1
  - execution-export-tool PASS exit=0
- 2026-12-08T05:34:17.850Z PASS commands=1/1 executed=1 deduped=0 elapsed=8875ms tests=088242569732 head=8440ff3c1d61 dirty=1 tests-changed
  - execution-export-tool PASS exit=0
- 2026-12-08T05:39:43.012Z PASS commands=1/1 executed=1 deduped=0 elapsed=9370ms tests=088242569732 head=5b514aea282f dirty=1 tests-changed
  - execution-export-tool PASS exit=0
## TASK-005: export_skill_package（平台版 + 草稿）

- **Status**: done
- **Depends**: TASK-001, TASK-002
- **Source**: `.code-flow/tasks/2026-12-07/chat-export-and-skill-files/chat-export-and-skill-files.backend.design.md#5 Skill 包导出`
- **Scenarios**: S-03, S-04, B-03
- **Spec-Refs**: artifact/harness-skill
- **Paths**: packages/agent-tools/src/muad_agent_tools/runtime/exports.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/export_ports.py, tests/agent_runtime/test_export_skill_package.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "skill-package-export",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_runtime/test_export_skill_package.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

新增 `export_skill_package`：`source=skill` 读当前 Run 生效 Skill 的原始 zip，校验 checksum；`source=draft` 读当前用户/Agent 的草稿 archive；二进制逐字节一致；文件名安全处理；登记 artifact、走 `DeliveryPort`、同 Run 去重；只允许当前可见 Skill + 自己的草稿。

### Checklist

- [x] `source=skill` 通过 `SkillCatalogPort` 读原始 artifact 字节，校验 checksum
- [x] `source=draft` 通过 `DraftPort` 读 archive，`draft_id`/`key` 二选一且一致
- [x] 文件名 `safe_key`/`safe_version`，非法/空 version 回退 artifact_id
- [x] 只允许当前 Run 生效 Skill / 当前 tenant+owner+agent 草稿
- [x] 一个 artifact；同 Run 重复调用复用；交付状态如实返回
- [x] 测试覆盖 approved/draft、二进制、checksum、越权、文件名、重复、交付失败

### Spec Delta

```json
[]
```

### Log

- [2026-12-08] created
- [2026-12-08T03:03:33.227Z] started tests=81e78f5a31ff

### Verification

- 尚未执行
- 2026-12-08T03:03:39.147Z PASS commands=1/1 executed=1 deduped=0 elapsed=5805ms tests=81e78f5a31ff head=5b25526975d9 dirty=1
  - skill-package-export PASS exit=0
## TASK-006: Skill 过程文件与交付物分离

- **Status**: done
- **Depends**:
- **Source**: `.code-flow/tasks/2026-12-07/chat-export-and-skill-files/chat-export-and-skill-files.backend.design.md#6 Skill 过程文件与交付物分离`
- **Scenarios**: S-05, B-04, B-05
- **Spec-Refs**: artifact/harness-skill
- **Paths**: skills/self-skill-creator, skills/self-skill-review, skills/_templates, skills/README.md, tests/skills/test_self_skill_creator_guidance.py, tests/skills/self_skill_review/test_check.py, tests/skills/test_smoke_platform.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "skill-file-separation",
    "argv": ["uv", "run", "pytest", "-q", "tests/skills/test_self_skill_creator_guidance.py", "tests/skills/self_skill_review/test_check.py", "tests/skills/test_smoke_platform.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

把 Skill 过程文件与最终交付物分开：`SKILL_DATA_DIR` 放状态/缓存/原始响应/过程 JSON，`SKILL_OUTPUT_DIR` 只放最终交付物。更新 `self-skill-creator`、`self-skill-review` SS-R010、`business-skill-python` 模板与 README；不加运行时 `outputs` 白名单，不改 `collect_outputs`。

### Checklist

- [x] `self-skill-creator` Step 5/6：DATA/OUTPUT 分离、输出目录自检、出现过程文件判失败
- [x] `references/skill-output-dir.md`：禁止文件示例、交付前自检
- [x] `self-skill-review` SS-R010：DATA/OUTPUT 都允许；`/tmp` 仅临时；其他绝对路径/未使用目录报错
- [x] `business-skill-python/scripts/run.py`：DATA 状态示例，OUTPUT 只写 `result.json`
- [x] 模板 README/SKILL.md、`skills/README.md` 同步
- [x] 测试覆盖 DATA 写入通过、`/tmp` warning、绝对路径报错、模板运行后 OUTPUT 只有 `result.json`
- [x] 不新增 `outputs` 白名单，不改 `collect_outputs`
- [x] `asset-discovery` 平台草稿按 S-05 单独验收

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "artifact/harness-skill",
    "rule": "Skill 过程状态、缓存、原始响应和临时文件不得写入 SKILL_OUTPUT_DIR；输出目录只放本次交付物。导出 Skill 包必须读取原始 artifact/草稿 archive 字节，禁止经文本读取或模型转写。",
    "evidence": "chat-export-and-skill-files.backend.design.md §5.2/§6；方案 A 不加运行时 outputs 白名单"
  }
]
```

### Log

- [2026-12-08] created
- [2026-12-08T03:03:49.099Z] started tests=7e24bc183c03
- [2026-12-08T03:09:59.837Z] reopen: review: judge process files by purpose, not filename

### Verification

- 尚未执行
- 2026-12-08T03:05:41.536Z FAIL commands=0/1 executed=1 deduped=0 elapsed=11232ms tests=7e24bc183c03 head=f17d80c338a0 dirty=1
  - skill-file-separation FAIL exit=1
- 2026-12-08T03:06:13.907Z PASS commands=1/1 executed=1 deduped=0 elapsed=10512ms tests=7e24bc183c03 head=f17d80c338a0 dirty=1
  - skill-file-separation PASS exit=0
- 2026-12-08T03:10:10.556Z PASS commands=1/1 executed=1 deduped=0 elapsed=10527ms tests=7e24bc183c03 head=8ec0d248bf37 dirty=1
  - skill-file-separation PASS exit=0

## TASK-007: Claude review 收口（P0/P1/P2）

- **Status**: done
- **Depends**: TASK-003, TASK-004, TASK-005
- **Source**: 本次 Claude 深度 review 的已确认问题；对齐结论见对话
- **Scenarios**: S-01, S-02, S-04, B-01, B-02
- **Spec-Refs**: arch/harness-arch, artifact/harness-skill, im/harness-im, api/harness-api, snapshot/harness-snapshot
- **Paths**: packages/agent-tools/src/muad_agent_tools/ports.py, packages/agent-tools/src/muad_agent_tools/runtime/exports.py, apps/agent-runtime/src/muad_agent_runtime/application/export_ports.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/console_client.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/execution_export_repository.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_render.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_service.py, apps/console-platform/backend/src/muad_console_platform/api/execution_export.py, tests/agent_runtime/test_export_tools.py, tests/agent_runtime/test_export_skill_package.py, tests/agent_runtime/test_export_ports.py, tests/agent_runtime/test_console_export_client.py, tests/agent_runtime/test_draft_tools.py, tests/agent_runtime/test_output_artifacts.py, tests/console_internal/test_internal_execution_export.py, tests/console_platform/test_execution_export_api.py, tests/console_platform/test_execution_export_render.py, tests/console_platform/test_execution_export_business_fields.py, tests/console_platform/test_execution_export_repository.py, tests/skills/test_execution_export_skill.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "review-remediation",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_runtime/test_export_tools.py", "tests/agent_runtime/test_export_skill_package.py", "tests/agent_runtime/test_export_ports.py", "tests/agent_runtime/test_console_export_client.py", "tests/agent_runtime/test_draft_tools.py", "tests/agent_runtime/test_output_artifacts.py", "tests/console_internal/test_internal_execution_export.py", "tests/console_platform/test_execution_export_api.py", "tests/console_platform/test_execution_export_render.py", "tests/console_platform/test_execution_export_business_fields.py", "tests/console_platform/test_execution_export_repository.py", "tests/skills/test_execution_export_skill.py", "tests/architecture/test_capacity_webchat_worker_console_metrics.py"],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "typecheck",
    "argv": ["uv", "run", "mypy", "apps", "packages"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

收口 Claude review 确认的问题：mypy strict；draft_id 路径；导出 60s 请求级 timeout；先查 artifact manifest、命中不重渲染；TASK 截断计数；count 降级可见；trace_id；去重锁/死 checksum/死 port 方法；参数契约与 source 命名空间。

### Checklist

- [x] mypy `apps packages` 0 error
- [x] `draft_id` 走 `metadata(draft_id) -> review_archive(key)`，不再调用不存在的 `DraftShellRunner.fetch_archive`
- [x] 导出请求级 60s timeout，仍使用 control 池
- [x] 先按逻辑路径 + source 查 artifact；命中直接返回 manifest，不调用 Console、不重渲染
- [x] TASK 截断先算 omitted 再截断；TASK event/children 计数与 report/header 一致
- [x] `_count` 失败 warning + metric，不静默
- [x] 导出传 `current_trace_id()`
- [x] 删除 singleflight 锁、死 checksum、port 死方法；参数契约一致；source 隔离
- [x] 补 draft_id、不同 checksum、TASK 截断用例；Fake 与生产同形

### Spec Delta

```json
[]
```

### Log

- [2026-12-08T06:06:07.461Z] started tests=c94a23040db7

### Verification

- 2026-12-08T06:30:03.759Z PASS commands=2/2 executed=2 deduped=0 elapsed=44402ms tests=7a717380ba48 head=f23ba73d7a39 dirty=1 tests-changed
  - review-remediation PASS exit=0
  - typecheck PASS exit=0

## TASK-008: 验收反馈修复（Task 计数 / get_task 404 / 基于生效 Skill 建草稿）

- **Status**: done
- **Depends**: TASK-004, TASK-005, TASK-007
- **Source**: 2026-12-08 手动验收反馈
- **Scenarios**: S-02, S-06, B-06, E-06
- **Spec-Refs**: arch/harness-arch, artifact/harness-skill, api/harness-api, snapshot/harness-snapshot
- **Paths**: apps/console-platform/backend/src/muad_console_platform/application/execution_export_view.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/execution_export_repository.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_shell.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, packages/agent-core/src/muad_agent_core/failures.py, packages/agent-tools/src/muad_agent_tools/runtime/exports.py, config/agent-messages.yaml, skills/execution-export, skills/self-skill-creator, tests/console_platform/test_execution_export_repository.py, tests/console_platform/test_execution_export_task_events.py, tests/agent_runtime/test_export_tools.py, tests/agent_runtime/test_finalization_render.py, tests/agent_runtime/test_worker_error_contract.py, tests/agent_runtime/test_draft_tools.py, tests/agent_runtime/test_draft_import.py, tests/agent_runtime/test_skill_tools.py, tests/agent_core/test_failure_hints.py, tests/skills/test_execution_export_skill.py, tests/skills/test_self_skill_creator_guidance.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "acceptance-remediation",
    "argv": ["uv", "run", "pytest", "-q", "tests/console_platform/test_execution_export_api.py", "tests/console_platform/test_execution_export_render.py", "tests/console_platform/test_execution_export_repository.py", "tests/console_platform/test_execution_export_task_events.py", "tests/agent_runtime/test_export_tools.py", "tests/agent_runtime/test_finalization_render.py", "tests/agent_runtime/test_worker_error_contract.py", "tests/agent_runtime/test_draft_tools.py", "tests/agent_runtime/test_draft_import.py", "tests/agent_runtime/test_skill_tools.py", "tests/agent_core/test_failure_hints.py", "tests/skills/test_execution_export_skill.py", "tests/skills/test_self_skill_creator_guidance.py"],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "typecheck",
    "argv": ["uv", "run", "mypy", "apps", "packages"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

收口 2026-12-08 手动验收反馈：

- TASK 导出根任务事件重复、`summary.event_count` 与 timeline/CSV/metadata 不一致；修复为根事件只取一次、summary 取最终 timeline 长度。
- `get_task` 只读 404 被当成 STOP，阻断同轮 `export_execution_record`；改为普通工具失败，并增加用户可见的“当前用户任务列表中没有这个任务”专用文案。
- 用户基于当前 Run 已生效 Skill 建草稿时，不再依赖 `export_skill_package`；`skill_draft import` 新增 `skill_key`，直接按快照原始包字节导入。`read_skill_resource` 对二进制显式拒绝，避免静默替换。
- 导出报告可读性：timing 字段化、Agent/用户名称补齐、包内说明 `ASSISTANT_DELTA` 排除口径。

### Checklist

- [x] TASK 导出 `tasks[].events` 不再包含根任务重复事件
- [x] `summary.event_count` 与 timeline / events.csv / metadata 一致
- [x] `get_task` 只读 404 不再单独硬停止，导出可继续
- [x] `get_task` 404 文案区分“当前用户看不到”和“目标不存在”
- [x] `skill_draft import` 支持 `skill_key`，按当前 Run 快照原始包字节导入
- [x] 基于生效 Skill 建草稿不依赖 `execution-export` grant
- [x] `read_skill_resource` 非 UTF-8 资源返回 `SKILL_RESOURCE_NOT_TEXT`，不再替换字节
- [x] `report.md` 耗时字段可读，不输出 Python dict
- [x] `execution.agent.name` / `actor.name` 从控制面补齐
- [x] 包内说明 `ASSISTANT_DELTA` 排除口径
- [x] PRD / 后端设计 / scenarios 同步更新

### Spec Delta

```json
[]
```

### Log
- [2026-12-08T09:09:23.464Z] reopen: export report readability fixes

### Verification
- 2026-12-08T09:05:07.489Z PASS commands=2/2 executed=2 deduped=0 elapsed=6338ms tests=347b411bbd42 head=ebe35d62eb77 dirty=0
  - acceptance-remediation PASS exit=0
  - typecheck PASS exit=0
- 2026-12-08T09:09:30.045Z PASS commands=2/2 executed=2 deduped=0 elapsed=6476ms tests=347b411bbd42 head=464a3f985d76 dirty=1
  - acceptance-remediation PASS exit=0
  - typecheck PASS exit=0

## TASK-009: GPT review P1/P2 修复

- **Status**: done
- **Depends**: TASK-004, TASK-005, TASK-007, TASK-008
- **Source**: 2026-12-08 GPT review（暂缓归档结论）
- **Scenarios**: E-07, E-08, E-09, E-10, B-08, B-09, B-10
- **Spec-Refs**: arch/harness-arch, artifact/harness-skill, api/harness-api, im/harness-im, snapshot/harness-snapshot
- **Paths**: packages/agent-tools/src/muad_agent_tools/ports.py, packages/agent-tools/src/muad_agent_tools/runtime/exports.py, packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/skill/invocation.py, packages/contracts/src/muad_contracts/delivery.py, apps/agent-runtime/src/muad_agent_runtime/application/attachment*/**, apps/agent-runtime/src/muad_agent_runtime/application/draft_import.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_draft_client.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_*.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/execution_export_repository.py, apps/im-gateway/src/muad_im_gateway/api/delivery.py, apps/im-gateway/src/muad_im_gateway/channels/base.py, apps/im-connector/src/muad_im_connector/channels/wecom/adapter.py, packages/contracts/src/muad_contracts/im.py, packages/contracts/src/muad_contracts/resolve.py, packages/skill-sdk/src/muad_skill_sdk/skill_package.py, apps/im-connector/src/muad_im_connector/outbound.py, apps/console-platform/backend/src/muad_console_platform/application/skill_draft_service.py, apps/console-platform/backend/src/muad_console_platform/api/internal_skill_drafts.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/skill_draft_repository.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/skill_repository.py, docs/configuration-inventory.csv, tests/agent_runtime, tests/agent_core, tests/gateway, tests/console_platform
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "review-remediation",
    "argv": ["uv", "run", "pytest", "-q", "tests/console_platform/test_execution_export_api.py", "tests/console_platform/test_execution_export_render.py", "tests/console_platform/test_execution_export_repository.py", "tests/console_platform/test_execution_export_task_events.py", "tests/agent_runtime/test_export_tools.py", "tests/agent_runtime/test_export_skill_package.py", "tests/agent_runtime/test_export_ports.py", "tests/agent_runtime/test_draft_tools.py", "tests/agent_runtime/test_draft_import.py", "tests/agent_runtime/test_skill_tools.py", "tests/agent_runtime/test_capacity_webchat_reply_generations.py", "tests/agent_runtime/test_capacity_webchat_runtime_wiring.py", "tests/agent_runtime/test_console_export_client.py", "tests/agent_runtime/test_scheduled_v2_runtime_adapter.py", "tests/agent_core/test_runner.py", "tests/agent_core/test_agent_skill_invocation.py", "tests/gateway/test_artifact_delivery.py", "tests/gateway/test_delivery_protocol.py", "tests/gateway/test_wecom_outbound_upload.py", "tests/test_configuration_inventory.py", "tests/console_skill/test_resolve_skills.py", "tests/console_platform/test_skill_draft_diagnostics.py", "tests/console_platform/test_execution_export_e02.py", "tests/console_platform/test_execution_export_e03.py", "tests/console_platform/test_execution_export_business_fields.py", "tests/console_internal/test_internal_execution_export.py", "tests/agent_runtime/test_export_delivery.py", "tests/gateway/test_delivery_api.py", "tests/gateway/test_delivery_stream.py"],
    "timeout": 300,
    "parallel": false
  },
  {
    "id": "typecheck",
    "argv": ["uv", "run", "mypy", "apps", "packages"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

修复 GPT review 确认的 P1/P2：

- 执行导出要求正式 ADMIN Skill 身份及逐用户 grant，USER 同名 Skill 不生效。
- 恢复未知写重叠门禁，独立目标继续执行。
- 导出 only-file 交付，渠道不降级链接；导出工具返回 typed `DELIVERY_FAILED`。
- 最终报告统一生成计数/字节/完整性；max_events 精确、max_bytes 硬上限、非终态 complete=false。
- 正式 Skill 按 artifact_id、草稿按实际 draft_id+revision 去重；按 ID 直接取草稿包。
- 单层包装 Skill 包导入按包根归一化。
- argv 数值转换异常/非有限值统一映射。
- 渲染前释放 DB 连接并转线程；重生成配置清单。

### Checklist

- [x] Console 仅为绑定 Agent 且获显式授权的用户解析 ADMIN / SELECTED `execution-export`
- [x] 未知写重叠目标派发前阻断，独立目标继续
- [x] 导出 only-file，企微超限不发链接
- [x] 导出工具 FAILED/DEGRADED 返回 typed 失败
- [x] 最终报告统一计数/字节/完整性，非终态 complete=false
- [x] 正式包 artifact_id 去重、草稿 draft_id+revision 去重
- [x] 草稿按 ID 直接取包，不走 key 转查
- [x] 单层包装包按包根导入
- [x] argv 数值异常/非有限值拒绝
- [x] 配置清单门禁通过

- [x] 企微仅直传意图随持久出站命令到适配器，普通投递指纹保持规范化身份
- [x] 裁剪后 Task 根事件及拓扑一致，按实际 ZIP/JSON 字节校验上限，未知精确总数显式标出
- [x] 两种草稿取包方式共用锁和版本，命中条件请求跳过重打包
- [x] 正式 Skill 产物命中时跳过原包读取与哈希
- [x] 导入使用 SDK 包根规则，保留包根内成员字节

### Spec Delta

```json
[
  {
    "id": "execution-export-identity",
    "op": "add",
    "target": "artifact/harness-skill",
    "evidence": "GPT review P1: USER 同名 execution-export 获批后会继承租户级执行导出能力；Console 只向获显式授权的主体解析正式 Skill，Runtime 使用冻结结果。",
    "rule": "租户级执行导出能力只对正式 ADMIN Skill、当前 Agent 绑定及显式用户 grant 同时生效的冻结执行开放。系统级或全员可用的 Skill 可见性不得授予该能力。"
  },
  {
    "id": "binary-export-finalization",
    "op": "add",
    "target": "api/harness-api",
    "evidence": "GPT review P1: 本地复现 max_events=3 返回 6 条、TASK 65→40 时 summary/header 不一致、1024 字节预算仍返回超大 JSON、RUNNING Run complete=true。",
    "rule": "二进制执行导出必须先完成最终裁剪，并由同一份最终报告生成 summary、CSV 与响应头；事件预算和所请求格式的成品字节预算以导出设置为准。精确总量不可得时显式标未知，已观察到的遗漏只能作为下界。执行未终结或包被截断时标记不完整。"
  },
  {
    "id": "file-only-artifact-delivery",
    "op": "add",
    "target": "im/harness-im",
    "evidence": "GPT review P1: 企微超限先发送取件链接再返回 DEGRADED，导出工具随后只把 FAILED 写进正文，结构化 ToolResult 未表达失败。",
    "rule": "仅直传文件由受信产物或交付事实声明，随出站命令传给渠道。渠道无法直传时在发送前失败、保留产物，以类型化失败回应。交付指纹只计入实际约束，省略与默认等价的字段。"
  }
]
```

### Log
- [2026-12-08T09:54:45.585Z] reopen: final review remediation verification
- [2026-12-08T09:57:34.961Z] reopen: delivery fingerprint final check
- [2026-12-08T10:19:49.677Z] reopen: 复审确认的交付、授权、报告、草稿和性能回归
- [2026-12-08T12:08:57.140Z] reopen: 复用已登记的产物来源约束所有导出交付入口
- [2026-12-08T12:47:16.121Z] reopen: final pre-commit verification

### Verification
- 2026-12-08T09:51:53.856Z PASS commands=2/2 executed=2 deduped=0 elapsed=17099ms tests=638e134ae629 head=40b4fd966f1a dirty=1
  - review-remediation PASS exit=0
  - typecheck PASS exit=0
- 2026-12-08T09:55:18.361Z FAIL commands=0/2 executed=1 deduped=0 elapsed=30285ms tests=7d4150817922 head=40b4fd966f1a dirty=1
  - review-remediation FAIL exit=1
  - typecheck NOT-RUN
- 2026-12-08T09:55:52.933Z PASS commands=2/2 executed=2 deduped=0 elapsed=30755ms tests=655e59cadb6a head=40b4fd966f1a dirty=1
  - review-remediation PASS exit=0
  - typecheck PASS exit=0
- 2026-12-08T09:58:05.437Z PASS commands=2/2 executed=2 deduped=0 elapsed=30370ms tests=655e59cadb6a head=40b4fd966f1a dirty=1
  - review-remediation PASS exit=0
  - typecheck PASS exit=0
- 2026-12-08T12:05:10.918Z FAIL commands=0/2 executed=1 deduped=0 elapsed=47859ms tests=d140b248113e head=40b4fd966f1a dirty=1
  - review-remediation FAIL exit=1
  - typecheck NOT-RUN
- 2026-12-08T12:06:51.817Z FAIL commands=1/2 executed=2 deduped=0 elapsed=49709ms tests=d140b248113e head=40b4fd966f1a dirty=1
  - review-remediation PASS exit=0
  - typecheck FAIL exit=1
- 2026-12-08T12:08:23.218Z PASS commands=2/2 executed=2 deduped=0 elapsed=49130ms tests=d140b248113e head=40b4fd966f1a dirty=1
  - review-remediation PASS exit=0
  - typecheck PASS exit=0
- 2026-12-08T12:10:14.319Z PASS commands=2/2 executed=2 deduped=0 elapsed=48739ms tests=d140b248113e head=40b4fd966f1a dirty=1
  - review-remediation PASS exit=0
  - typecheck PASS exit=0
- 2026-12-08T12:48:04.887Z PASS commands=2/2 executed=2 deduped=0 elapsed=48654ms tests=d140b248113e head=40b4fd966f1a dirty=1
  - review-remediation PASS exit=0
  - typecheck PASS exit=0
