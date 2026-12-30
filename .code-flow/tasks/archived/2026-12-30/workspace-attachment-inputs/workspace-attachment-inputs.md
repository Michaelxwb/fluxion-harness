---
{"version":1,"requirement":"workspace-attachment-inputs"}
---
# 聊天附件用于工作区脚本

2026-12-30 按用户要求直接开发，采用已提出的非 ZIP 范围和容量方案。独立能力分别验证，最后集成。真实企微和网页使用[场景文档](workspace-attachment-inputs.scenarios.md)单独记录。测试使用隔离 PostgreSQL、Redis，禁用共享开发库。各任务遵循项目的严格类型、显式错误和脱敏约束。

**本地验证记录（2026-12-30）**

- TASK-001 至 TASK-005 的最终声明测试依次通过 44、52、12、141、312 例，均无跳过。TASK-005 在首轮后追加 Worker 定时任务的工具契约回归，保留原有测试。各组有重叠，按组记录。
- 另外 607 例相关回归通过，覆盖审批、运行恢复与取消、上下文压缩、网页上传暂存和 Worker 工作区。Ruff、mypy、后端及 Agent 文案检查通过。
- 隔离库集成测试用同会话历史 XLSX 和当前 CSV，执行固定脚本，核对登记事件、WebChat 站内交付回执、文件摘要与源表每一行。执行进程使用测试替身，另以 Linux 容器实测 bwrap。
- 真实 Linux bwrap 分别跑通普通和等字符量合成表。后者抽取长 5,738,411 字符，一次脚本执行后返回 167 字节摘要。回读产物核对 1,318 个唯一源行，未处理 0，证据为空的 30 行记为未判定，三组分别为 600、500、218 行。检索词出现 7 次，涉及 6 行。下一命令看不到上次输入。合成输入及独立逐行预期在本机 `.data/workspace-attachment-inputs/samples/`，未纳入版本库。
- 待验收项包括真实模型选件、企微先发后问及回传、浏览器交互、目标环境暂存盘并发容量与异常退出后的回收。未接触内网生产数据。归档前保留 Spec Delta。

**本地修复与复测（2026-12-31）**

- TASK-006、007、008 在首次修复后分别通过 77、94、4 例，失败和跳过均为 0。基于 `074b270cf4a` 的未提交工作树，三组均为 `tests_changed=false`、`dirty=true`。TASK-006 首次因工具描述变更触发请求快照差异，核实并同步快照后通过，保留首次失败记录。
- 隔离 PostgreSQL 和 Redis 上补跑 109 例，全部通过，仅有两条第三方依赖弃用警告。覆盖附件授权、历史裁剪与恢复、工作区维护、共享阅读工具，以及企微协议的双路径取件、分片上传、明确失败重试和迟到回执。未执行全量验收套件。
- 变更相关文件 Ruff、9 个生产文件 mypy 通过。按 S-45 核对模型池选择、模型派发、审计与恢复逻辑后，仅更新执行器文件的基线摘要及审阅记录，模型、MCP、记忆三组基线检查通过。
- 通过 Kimi WebBridge 复测 8 个首轮失败场景，补验同名正反向对账和等字符量大表。两轮合计 15 项通过、2 项部分验证。真实企微收发及外部通道故障仍待验证，详见[修复后复测记录](workspace-attachment-inputs.scenarios.md#2026-12-31-修复后复测)。本机开发服务已恢复。

**补充验证（2026-12-31）**

- 附件往返组首跑 15 例通过、1 例失败。单跑复现图片回传失败，验收模型探针把 `view_image` 工具结果后附带的图片识别为用户新消息，重复请求重看直至超限。修正探针的轮次判断，新增回归同时覆盖真正的新文字和图文消息。产品的图片限制保持原值。修复后整组 16 例通过。
- TASK-007 将探针契约纳入声明，当时的 `code-flow task finish` 通过 99 例，无失败或跳过。该次 `tests_changed=true`、`dirty=true`，基于 `074b270cf4a`。
- 停止本地开发服务后，在独立 PostgreSQL 和 Redis 上分组跑通 215 个不同的验收用例，含上面的 16 例，覆盖企微收件与回传、通道故障、沙箱、执行进度、恢复和压缩。另跑渠道、交付与审计相关回归 584 例，全通过，无跳过。两类测试分别出现一条 `Connection._cancel` 协程未等待警告和两条 websockets 依赖弃用警告。各轮数据按组记录，不累加为全仓覆盖率。
- 通过 Kimi WebBridge 重跑其余 6 个 WebChat 场景并补充企微 SDK 本机协议测试。按最终答复准确性计，当轮 13 项通过，B-04 和 E-06 未通过，S-01 和 E-05 部分验证。详见[补充验收](workspace-attachment-inputs.scenarios.md#2026-12-31-补充验收)。

**计数与恢复答复修复（2026-12-31）**

- B-04 在 ZIP 清单区分成员字节和正文字符，文本合计仅覆盖可读成员，分页和搜索位置仍共用整份预览。S-02、E-06 用 CSV 解析器统计记录，整份一次读完时才附上物理行数。状态追问在首次请求模型时即提示复用结果、按证据说明进度。
- 最终一轮 `code-flow task finish` 的 TASK-006、007、008 依次通过 78、103、4 例，`tests_changed` 依次为 `false`、`true`、`false`。基于 `074b270cf4a`，三组均为 `dirty=true`。早一轮 103、4 例及额外 136 例有重叠，不重复计入。
- 独立 PostgreSQL 和 Redis 另跑共享阅读、附件授权、压缩包和 S-45 共 62 例。最终一轮合计 247 例通过，无失败或跳过。Ruff 和 5 个生产文件的 mypy 通过。复核执行器变更仅调整此前附件系统提示后，更新 S-45 执行器摘要和审阅说明。
- 真实模型的对话结果、复测限制和历史偏差见[计数修复复测](workspace-attachment-inputs.scenarios.md#2026-12-31-计数修复复测)。

## TASK-001: 仅为当次工作区命令挂载只读输入目录

- **Status**: done
- **Depends**:
- **Source**: workspace-attachment-inputs.design.md#36-接口设计, workspace-attachment-inputs.design.md#37-质量实现方案
- **Scenarios**: S-01, B-02, B-03, E-02, E-03, E-06
- **Spec-Refs**: artifact/harness-skill, arch/harness-arch, logging/harness-log, secret/harness-secret, platform/harness-project-platform, test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/**, tests/acceptance/user_skill_sandbox/workspace_*.py, tests/agent_core/test_sandbox_runner.py, tests/acceptance/user_skill_sandbox/test_s_11.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "input-001",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--",
      "--tb=short",
      "-rs",
      "tests/agent_core/test_sandbox_runner.py",
      "tests/acceptance/user_skill_sandbox/test_s_11.py"
    ],
    "timeout": 360,
    "parallel": false
  }
]
```

### Description

API-03、INV-03、RISK-02，§3.7 步骤 3–6。工作区请求接收可选受信目录提供者，在有效租约内只读挂载，平台上下文和出口挂载共存。

- **Invariants / Failure cases**: API-03、INV-03、RISK-02，§3.7 步骤 3–6。失败及重入保持已确认事实，不重复未知操作。
- **Verification**: TC-04 验证正常、未选件、修改或删除、平台分支、取消与启动失败，无安全沙箱时拒绝。
- **Non-goals / Compatibility**: 不改变无输入调用、草稿和网络权限，挂载不能覆盖既有目标。

### Checklist

- [x] 真实 Linux 探针验证只读和按次回收
- [x] 保留平台会话与出口，拒绝宿主直跑并脱敏启动错误

### Spec Delta

```json
[]
```

### Log

- [2026-12-30] created
- [2026-12-30T14:34:25.106Z] started tests=bd9392b34863

### Verification

- 2026-12-30T14:46:39.915Z PASS commands=1/1 executed=1 deduped=0 elapsed=27502ms tests=bd9392b34863 head=074b270cf4ac dirty=1
  - input-001 PASS exit=0

## TASK-002: 批量授权并准备私有输入

- **Status**: done
- **Depends**:
- **Source**: workspace-attachment-inputs.design.md#36-接口设计, workspace-attachment-inputs.design.md#37-质量实现方案
- **Scenarios**: S-01, S-02, S-03, E-01, E-02, B-02, B-04
- **Spec-Refs**: artifact/harness-skill, auth/harness-auth, im/harness-im, persistence/harness-data, logging/harness-log, arch/harness-arch, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/workspace_inputs.py, tests/agent_runtime/test_workspace_inputs.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "input-002",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--",
      "--tb=short",
      "-rs",
      "tests/agent_runtime/test_workspace_inputs.py"
    ],
    "timeout": 360,
    "parallel": false
  }
]
```

### Description

API-03、INV-01/02、RISK-01/02，§3.5、§3.7 步骤 2–3、6。由受信身份联查入站制品、会话、来源及当前 Run，按请求顺序流式暂存并复核。

- **Invariants / Failure cases**: API-03、INV-01/02、RISK-01/02，§3.5、§3.7 步骤 2–3、6。失败及重入保持已确认事实，不重复未知操作。
- **Verification**: TC-02/03 用真实 PG 和文件系统验证空归属列、历史、越权、删除、两种校验值、链接、批量上限、取消和半途失败。
- **Non-goals / Compatibility**: 不改普通阅读范围、不跟随链接、不以文件名或暂存上传身份授权。

### Checklist

- [x] 授权失败整批拒绝，批量查询且启动前重验
- [x] 仅允许已准入非 ZIP，校验大小与内容，失败和取消清理

### Spec Delta

```json
[]
```

### Log

- [2026-12-30] created
- [2026-12-30T14:34:25.239Z] started tests=3caca6d4c576

### Verification

- 2026-12-30T14:45:32.643Z FAIL commands=0/1 executed=1 deduped=0 elapsed=37041ms tests=3caca6d4c576 head=074b270cf4ac dirty=1
  - input-002 FAIL exit=2
- 2026-12-30T14:47:37.173Z PASS commands=1/1 executed=1 deduped=0 elapsed=35302ms tests=3caca6d4c576 head=074b270cf4ac dirty=1
  - input-002 PASS exit=0

## TASK-003: 将带附件的命令批准绑定到完整参数

- **Status**: done
- **Depends**:
- **Source**: workspace-attachment-inputs.design.md#36-接口设计, workspace-attachment-inputs.design.md#37-质量实现方案
- **Scenarios**: E-01, E-06, B-02, B-03
- **Spec-Refs**: snapshot/harness-snapshot, rel/harness-rel, persistence/harness-data, arch/harness-arch, test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/agent/**, packages/agent-core/src/muad_agent_core/adjudication/**, apps/agent-runtime/src/muad_agent_runtime/application/adjudication/**, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/execution_checkpoint.py, tests/agent_core/adjudication/**, tests/agent_core/adjudication/test_review_pending_synthesis.py, tests/agent_runtime/test_command_review_resume_replay.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "input-003",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--",
      "--tb=short",
      "-rs",
      "tests/agent_core/adjudication/test_review_pending_synthesis.py",
      "tests/agent_runtime/test_command_review_resume_replay.py"
    ],
    "timeout": 360,
    "parallel": false
  }
]
```

### Description

API-02、INV-04、RISK-01，§3.7 步骤 2、4、5。冻结批准恢复与再次提议时均核对操作身份，保持命令审计哈希的原始含义。

- **Invariants / Failure cases**: API-02、INV-04、RISK-01，§3.7 步骤 2、4、5。失败及重入保持已确认事实，不重复未知操作。
- **Verification**: TC-08 覆盖批准重放、换件、增删、调序、伪造相同调用 ID、拒绝与无附件原行为。
- **Non-goals / Compatibility**: 不放宽审核模式或未知副作用重试，不改变原事件结构。

### Checklist

- [x] 批准身份区分带件与普通命令
- [x] 重入校验与失败回归

### Spec Delta

```json
[]
```

### Log

- [2026-12-30] created
- [2026-12-30T14:34:25.367Z] started tests=92992bed27b5

### Verification

- 2026-12-30T14:44:40.971Z PASS commands=1/1 executed=1 deduped=0 elapsed=8642ms tests=92992bed27b5 head=074b270cf4ac dirty=1
  - input-003 PASS exit=0

## TASK-004: 改进选件、分页、搜索与范围说明

- **Status**: done
- **Depends**:
- **Source**: workspace-attachment-inputs.design.md#36-接口设计, workspace-attachment-inputs.design.md#37-质量实现方案
- **Scenarios**: S-03, S-04, S-05, E-01, E-04, B-01, B-05, B-06
- **Spec-Refs**: im/harness-im, artifact/harness-skill, snapshot/harness-snapshot, i18n/harness-i18n, arch/harness-arch, test/harness-test
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/attachments.py, packages/agent-tools/src/muad_agent_tools/runtime/attachments.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/inbound.py, apps/agent-runtime/src/muad_agent_runtime/application/continuation_execution.py, tests/agent_core/test_shared_attachment_tools.py, tests/agent_runtime/test_attachment_tools.py, tests/agent_runtime/test_continuation_loading.py, tests/agent_runtime/test_workspace_file_tool.py, tests/agent_runtime/test_inbound_attachments.py, tests/agent_worker/test_agentic_artifact_parity.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "input-004",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--",
      "--tb=short",
      "-rs",
      "tests/agent_core/test_shared_attachment_tools.py",
      "tests/agent_runtime/test_attachment_tools.py",
      "tests/agent_runtime/test_continuation_loading.py",
      "tests/agent_runtime/test_workspace_file_tool.py",
      "tests/agent_runtime/test_inbound_attachments.py",
      "tests/agent_worker/test_agentic_artifact_parity.py"
    ],
    "timeout": 360,
    "parallel": false
  }
]
```

### Description

API-01/05/06、INV-01/07、RISK-03，§3.7 步骤 1、5。续跑恢复上传顺序，按指代选件，满页探测 EOF，搜索多探测一次。

- **Invariants / Failure cases**: API-01/05/06、INV-01/07、RISK-03，§3.7 步骤 1、5。失败及重入保持已确认事实，不重复未知操作。
- **Verification**: TC-02/05/06 逐段拼接含 Unicode 的文本和 XLSX，验证恰满页及搜索四种边界、方向和历史歧义。
- **Non-goals / Compatibility**: 不提高阅读预算，不用关键词硬路由，不让 Worker 获得原件能力。

### Checklist

- [x] 明确先发后问与同名澄清，保持入站顺序
- [x] 校正翻页范围和搜索命中口径

### Spec Delta

```json
[]
```

### Log

- [2026-12-30] created
- [2026-12-30T14:34:25.483Z] started tests=c49f0115c0f6

### Verification

- 2026-12-30T14:49:16.255Z FAIL commands=0/1 executed=1 deduped=0 elapsed=80683ms tests=c49f0115c0f6 head=074b270cf4ac dirty=1
  - input-004 FAIL exit=2
- 2026-12-30T14:51:06.652Z PASS commands=1/1 executed=1 deduped=0 elapsed=87876ms tests=c49f0115c0f6 head=074b270cf4ac dirty=1
  - input-004 PASS exit=0

## TASK-005: 装配交互式工作区输入并验证原件到交付

- **Status**: done
- **Depends**: TASK-001, TASK-002, TASK-003, TASK-004
- **Source**: workspace-attachment-inputs.design.md#36-接口设计, workspace-attachment-inputs.design.md#37-质量实现方案
- **Scenarios**: S-01, S-02, S-03, S-04, S-05, E-01, E-02, E-03, E-04, E-05, E-06, B-01, B-02, B-03, B-04, B-05, B-06
- **Spec-Refs**: artifact/harness-skill, snapshot/harness-snapshot, im/harness-im, platform/harness-project-platform, arch/harness-arch, auth/harness-auth, i18n/harness-i18n, secret/harness-secret, persistence/harness-data, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/**, packages/agent-tools/src/muad_agent_tools/**, config/agent-messages.yaml, packages/agent-core/src/muad_agent_core/failures.py, packages/agent-core/src/muad_agent_core/adjudication/policy.py, packages/agent-core/src/muad_agent_core/agent/runner.py, tests/agent_core/test_failure_hints.py, tests/agent_core/test_agent_messages.py, tests/agent_core/adjudication/test_review_pending_synthesis.py, tests/agent_runtime/test_command_review_resume_replay.py, tests/agent_runtime/test_execution_defaults_settings.py, tests/agent_runtime/test_model_images.py, tests/agent_runtime/test_command_review_deadline.py, tests/agent_runtime/test_command_review_resume_preflight.py, tests/agent_runtime/test_workspace_attachment_report.py, tests/acceptance/user_skill_sandbox/fixtures/non_interference_baseline.json, tests/agent_runtime/test_workspace_inputs*.py, tests/agent_runtime/test_workspace_attachment_execution.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/agent_runtime/test_workspace_maintenance.py, tests/agent_runtime/test_snapshot_freeze.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_schedule_tool_policy.py, tests/agent_runtime/test_execution_audit.py, tests/agent_runtime/test_message_delivery_registration.py, tests/agent_runtime/test_message_delivery_recovery.py, tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py, tests/gateway/test_inbound_attachment_flow.py, tests/architecture/test_import_direction.py, tests/acceptance/user_skill_sandbox/test_s_45.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "input-005",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--",
      "--tb=short",
      "-rs",
      "tests/agent_runtime/test_workspace_attachment_execution.py",
      "tests/agent_runtime/test_workspace_attachment_report.py",
      "tests/agent_runtime/test_execution_defaults_settings.py",
      "tests/agent_runtime/test_model_images.py",
      "tests/agent_runtime/test_command_review_resume_preflight.py",
      "tests/agent_core/test_failure_hints.py",
      "tests/agent_core/test_agent_messages.py",
      "tests/agent_core/adjudication/test_review_pending_synthesis.py",
      "tests/agent_runtime/test_command_review_resume_replay.py",
      "tests/agent_runtime/test_command_review_deadline.py",
      "tests/agent_runtime/test_workspace_shell_tool.py",
      "tests/agent_runtime/test_workspace_maintenance.py",
      "tests/agent_runtime/test_snapshot_freeze.py",
      "tests/agent_runtime/test_skill_tools.py",
      "tests/agent_worker/test_schedule_tool_policy.py",
      "tests/agent_runtime/test_execution_audit.py",
      "tests/agent_runtime/test_message_delivery_registration.py",
      "tests/agent_runtime/test_message_delivery_recovery.py",
      "tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py",
      "tests/gateway/test_inbound_attachment_flow.py",
      "tests/architecture/test_import_direction.py",
      "tests/acceptance/user_skill_sandbox/test_s_45.py"
    ],
    "timeout": 360,
    "parallel": false
  }
]
```

### Description

API-01 至 API-06、INV-01 至 INV-07、RISK-01 至 RISK-03，§3.5–3.7 步骤 1–8。冻结能力，装配两个工作区分支，完善指令与拒绝反馈，贯通收件到交付。

- **Invariants / Failure cases**: API-01 至 API-06、INV-01 至 INV-07、RISK-01 至 RISK-03，§3.5–3.7 步骤 1–8。失败及重入保持已确认事实，不重复未知操作。
- **Verification**: TC-01/02/04/06/07/08/09 覆盖目标白名单、冻结恢复、平台、越权、样本逐行核对、产物和未知送达。真实客户端按场景独立验收。
- **Non-goals / Compatibility**: 不新增存储或 API，不给旧 Run 扩权，不改正式 Skill、Worker、登录态和交付重试。回退前收口带件运行。

### Checklist

- [x] 无附件原行为和禁用目标受测，普通工作区按次拿到原件
- [x] 合成表格和产物核对，审核非干扰基线及回归

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "artifact/harness-skill",
    "ref": "RULE-009",
    "before": "模型唯一执行入口是 execute(target=...)；删除 ToolRegistry 兼容命名空间与 execute_skill/run_skill_script/workspace_shell/skill_draft_shell 隐藏别名；能力声明与注册在装配期校验，提示词承诺不得无工具。",
    "rule": "模型唯一执行入口是 execute(target=...)；删除 ToolRegistry 兼容命名空间与 execute_skill/run_skill_script/workspace_shell/skill_draft_shell 隐藏别名；能力声明与注册在装配期校验，提示词承诺不得无工具。仅启用安全只读输入的交互式普通工作区允许 attachment_ids。宿主逐次校验当前会话入站原件归属，按序只读挂载并回收。批准绑定完整带件参数。",
    "evidence": "workspace-attachment-inputs API-02、API-03 及工作区隔离和审批重放回归"
  }
]
```

### Log

- [2026-12-30] created
- [2026-12-30T14:51:25.830Z] started tests=fc77a9bdb7e6

### Verification

- 2026-12-30T15:00:55.570Z FAIL commands=0/1 executed=1 deduped=0 elapsed=133899ms tests=fc77a9bdb7e6 head=074b270cf4ac dirty=1
  - input-005 FAIL exit=2
- 2026-12-30T15:06:32.399Z PASS commands=1/1 executed=1 deduped=0 elapsed=152758ms tests=90b5b0589a5e head=074b270cf4ac dirty=1 tests-changed
  - input-005 PASS exit=0

## TASK-006: 限制附件选取并说明不可用的原件能力

- **Status**: done
- **Depends**: TASK-005
- **Source**: workspace-attachment-inputs.design.md#36-接口设计, workspace-attachment-inputs.design.md#37-质量实现方案
- **Scenarios**: E-01, E-02, E-06, B-01, S-03, B-02
- **Spec-Refs**: artifact/harness-skill, snapshot/harness-snapshot, im/harness-im, i18n/harness-i18n, arch/harness-arch, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/**, packages/agent-tools/src/muad_agent_tools/**, tests/agent_runtime/test_attachment_selection.py, tests/agent_runtime/test_workspace_attachment_execution.py, tests/agent_runtime/test_skill_tools.py, tests/acceptance/user_skill_sandbox/fixtures/non_interference_baseline.json
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "input-006",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--",
      "--tb=short",
      "-rs",
      "tests/agent_runtime/test_attachment_selection.py",
      "tests/agent_runtime/test_workspace_attachment_execution.py",
      "tests/agent_runtime/test_skill_tools.py"
    ],
    "timeout": 360,
    "parallel": false
  }
]
```

### Description

在模型决策前明确可用能力、选件顺序和缺件停止条件，防止受限环境下查找宿主文件。

- **Invariants / Failure cases**: API-01、API-02、INV-01、RISK-01。对同名歧义仅比较元数据，保留显式多文件对账。原件访问仍逐次校验，复用已有身份和审批。
- **Verification**: TC-01、TC-02、TC-08。覆盖受限与正常环境、同名选择、明确对账、缺件和重新进入会话。
- **Non-goals / Compatibility**: 不做关键词路由，不改变普通无附件对话或扩大旧快照权限。

### Checklist

- [x] 在模型决策前明确可用能力、选件顺序和缺件停止条件，防止受限环境下查找宿主文件。
- [x] TC-01、TC-02、TC-08。覆盖受限与正常环境、同名选择、明确对账、缺件和重新进入会话。
- [x] E-06。状态追问在首次请求模型时即要求复用已核实结果，省略内部编号和路径，不猜测缺少证据的原因。

### Spec Delta

```json
[]
```

### Log

- [2026-12-31] created
- [2026-12-30T16:01:39.153Z] started tests=2e24c133cee7
- [2026-12-30T16:26:42.461Z] reopen: 复测补强缺件时只需重传故障项、定位用搜索和取消只读复核的模型提示
- [2026-12-30T16:31:14.699Z] reopen: 在工具选择前给出分批保存与只读核实进度的一致约束
- [2026-12-30T16:42:06.147Z] reopen: 补充 dev-unsafe 下已裁剪会话通过 RunService 恢复时的实际防护断言
- [2026-12-30T17:31:55.185Z] reopen: E-06 复测无工具的追问仍回显缩略附件编号、猜测进度文件缺失原因，把恢复答复要求放在首轮模型消息中

### Verification
- 2026-12-30T16:18:58.430Z FAIL commands=0/1 executed=1 deduped=0 elapsed=50672ms tests=2e24c133cee7 head=074b270cf4ac dirty=1
  - input-006 FAIL exit=2
- 2026-12-30T16:21:16.542Z PASS commands=1/1 executed=1 deduped=0 elapsed=55083ms tests=2e24c133cee7 head=074b270cf4ac dirty=1
  - input-006 PASS exit=0
- 2026-12-30T16:29:04.841Z PASS commands=1/1 executed=1 deduped=0 elapsed=63175ms tests=2e24c133cee7 head=074b270cf4ac dirty=1
  - input-006 PASS exit=0
- 2026-12-30T16:32:58.715Z PASS commands=1/1 executed=1 deduped=0 elapsed=50456ms tests=2e24c133cee7 head=074b270cf4ac dirty=1
  - input-006 PASS exit=0
- 2026-12-30T16:43:31.254Z PASS commands=1/1 executed=1 deduped=0 elapsed=66340ms tests=2e24c133cee7 head=074b270cf4ac dirty=1
  - input-006 PASS exit=0
- 2026-12-30T17:33:54.299Z PASS commands=1/1 executed=1 deduped=0 elapsed=56332ms tests=2e24c133cee7 head=074b270cf4ac dirty=1
  - input-006 PASS exit=0

## TASK-007: 澄清预览范围和搜索是否穷尽

- **Status**: done
- **Depends**: TASK-005
- **Source**: workspace-attachment-inputs.design.md#36-接口设计, workspace-attachment-inputs.design.md#37-质量实现方案
- **Scenarios**: S-02, S-04, B-04, B-05, B-06, E-06
- **Spec-Refs**: artifact/harness-skill, snapshot/harness-snapshot, im/harness-im, i18n/harness-i18n, arch/harness-arch, test/harness-test
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/attachments.py, packages/agent-tools/src/muad_agent_tools/shared/archive_reader.py, packages/agent-tools/src/muad_agent_tools/runtime/attachments.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/tools.py, tests/agent_runtime/test_attachment_tools.py, tests/agent_worker/test_schedule_tool_policy.py, tests/e2e/openai_probe_app.py, tests/e2e/test_openai_probe_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "input-007",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--",
      "--tb=short",
      "-rs",
      "tests/agent_runtime/test_attachment_tools.py",
      "tests/agent_worker/test_schedule_tool_policy.py",
      "tests/e2e/test_openai_probe_contract.py"
    ],
    "timeout": 360,
    "parallel": false
  }
]
```

### Description

优化阅读、搜索工具对模型的提示，准确区分总长、位置和是否还有更多。

- **Invariants / Failure cases**: API-05、API-06、INV-07。游标仅供原样续读，末页停止。未知值不得按零或上限报告。
- **Verification**: TC-05、TC-06。覆盖跨页、恰好读满、零命中和展示上限两侧，检查共享调用方。
- **Non-goals / Compatibility**: 不扩大读取预算，不新增全文扫描或改变匹配规则。

### Checklist

- [x] 优化阅读、搜索工具对模型的提示，准确区分总长、位置和是否还有更多。
- [x] TC-05、TC-06。覆盖跨页、恰好读满、零命中和展示上限两侧，检查共享调用方。
- [x] 验收模型探针识别重看图片附带的内容块，后续用户消息仍可启动新一轮工具调用。
- [x] B-04、E-06。区分 ZIP 全部预览和成员正文长度，仅整份 CSV 一次读完时报告含表头在内的物理行数。

### Spec Delta

```json
[]
```

### Log

- [2026-12-31] created
- [2026-12-30T16:01:38.862Z] started tests=390295c08d47
- [2026-12-30T16:22:13.077Z] reopen: WebChat 复测发现小分页的请求长度被误认为系统上限，区分两者并复验
- [2026-12-30T16:26:42.762Z] reopen: 复测发现 Excel 单元格内换行被解释为独立记录，补充准确的跨页提示
- [2026-12-30T16:39:43.718Z] reopen: 复现 CSV 使用 CRLF 时搜索位置与分页位置不一致，统一文本换行并回读校验
- [2026-12-30T16:55:11.800Z] reopen: 附件往返验收中模型探针把 view_image 的附图当成用户新一轮，重复读图直至超限，修复探针并补充回归
- [2026-12-30T17:18:56.081Z] reopen: B-04 复测三次将包含清单的 ZIP 预览总长误报为成员长度，E-06 混淆 CSV 记录与物理行，补充明确计量依据和分页回归
- [2026-12-30T17:32:45.457Z] reopen: B-04 清单总字节数只涵盖可读文本，明确排除二进制成员以避免被解释为全包解压字节数

### Verification
- 2026-12-30T16:07:07.565Z PASS commands=1/1 executed=1 deduped=0 elapsed=61070ms tests=390295c08d47 head=074b270cf4ac dirty=1
  - input-007 PASS exit=0
- 2026-12-30T16:23:57.021Z PASS commands=1/1 executed=1 deduped=0 elapsed=90596ms tests=390295c08d47 head=074b270cf4ac dirty=1
  - input-007 PASS exit=0
- 2026-12-30T16:30:51.390Z PASS commands=1/1 executed=1 deduped=0 elapsed=66927ms tests=390295c08d47 head=074b270cf4ac dirty=1
  - input-007 PASS exit=0
- 2026-12-30T16:41:14.787Z PASS commands=1/1 executed=1 deduped=0 elapsed=67288ms tests=390295c08d47 head=074b270cf4ac dirty=1
  - input-007 PASS exit=0
- 2026-12-30T16:58:02.649Z PASS commands=1/1 executed=1 deduped=0 elapsed=72122ms tests=290e58d5da9d head=074b270cf4ac dirty=1 tests-changed
  - input-007 PASS exit=0
- 2026-12-30T17:24:02.253Z PASS commands=1/1 executed=1 deduped=0 elapsed=74698ms tests=290e58d5da9d head=074b270cf4ac dirty=1 tests-changed
  - input-007 PASS exit=0
- 2026-12-30T17:35:08.687Z PASS commands=1/1 executed=1 deduped=0 elapsed=71163ms tests=290e58d5da9d head=074b270cf4ac dirty=1 tests-changed
  - input-007 PASS exit=0

## TASK-008: 据已保存进度核实分组并区分未知总量

- **Status**: done
- **Depends**: TASK-005
- **Source**: workspace-attachment-inputs.design.md#36-接口设计, workspace-attachment-inputs.design.md#37-质量实现方案
- **Scenarios**: E-03, E-04, E-06, S-01, S-05
- **Spec-Refs**: artifact/harness-skill, snapshot/harness-snapshot, im/harness-im, i18n/harness-i18n, arch/harness-arch, test/harness-test
- **Paths**: packages/agent-tools/src/muad_agent_tools/shared/execute.py, packages/agent-tools/src/muad_agent_tools/shared/attachments.py, packages/agent-tools/src/muad_agent_tools/runtime/attachments.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/**, tests/agent_runtime/test_workspace_attachment_report.py, tests/agent_runtime/test_attachment_progress.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "input-008",
    "argv": [
      "uv",
      "run",
      "python",
      "scripts/run_required_pytest.py",
      "--forbid-skips",
      "--require-db",
      "--require-migrations",
      "--",
      "--tb=short",
      "-rs",
      "tests/agent_runtime/test_workspace_attachment_report.py",
      "tests/agent_runtime/test_attachment_progress.py"
    ],
    "timeout": 360,
    "parallel": false
  }
]
```

### Description

要求分批处理同步保留可回读小计，恢复和损坏文件只报告可核实事实。

- **Invariants / Failure cases**: API-04、INV-07、RISK-03。已处理和未处理分开，失败与未知分别报告，保持不安全重试拦截。
- **Verification**: TC-07、TC-09。核对中断、无法解析和有证据的完整计数，复核执行提示及错误提示。
- **Non-goals / Compatibility**: 不自动重跑、不增加业务进度表、不修改交付协议。

### Checklist

- [x] 要求分批处理同步保留可回读小计，恢复和损坏文件只报告可核实事实。
- [x] TC-07、TC-09。核对中断、无法解析和有证据的完整计数，复核执行提示及错误提示。
- [x] E-06。恢复时复用可核实结果，按 CSV 语义统计记录，仅在请求并核实后报告整份物理行数。

### Spec Delta

```json
[]
```

### Log

- [2026-12-31] created
- [2026-12-30T16:01:39.030Z] started tests=56c8ddaea6ae
- [2026-12-30T16:31:14.458Z] reopen: 中断时标准输出可能丢失，明确第一批暂停前保存任务独立的小计文件
- [2026-12-30T17:22:44.718Z] reopen: E-06 复测追问时重复补充未经核实的 CSV 物理行数，恢复答复应只陈述可核实进度和结果，避免回显内部标识
- [2026-12-30T17:32:45.700Z] reopen: E-06 状态答复约束迁到每次带件会话的系统提示，删去执行工具中的重复说明和对应旧位置断言

### Verification
- 2026-12-30T16:08:44.509Z PASS commands=1/1 executed=1 deduped=0 elapsed=8293ms tests=56c8ddaea6ae head=074b270cf4ac dirty=1
  - input-008 PASS exit=0
- 2026-12-30T16:31:45.152Z PASS commands=1/1 executed=1 deduped=0 elapsed=8428ms tests=56c8ddaea6ae head=074b270cf4ac dirty=1
  - input-008 PASS exit=0
- 2026-12-30T17:24:38.078Z PASS commands=1/1 executed=1 deduped=0 elapsed=14556ms tests=56c8ddaea6ae head=074b270cf4ac dirty=1
  - input-008 PASS exit=0
- 2026-12-30T17:35:24.253Z PASS commands=1/1 executed=1 deduped=0 elapsed=11636ms tests=56c8ddaea6ae head=074b270cf4ac dirty=1
  - input-008 PASS exit=0
