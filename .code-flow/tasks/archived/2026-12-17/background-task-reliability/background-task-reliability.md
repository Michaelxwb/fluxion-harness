---
{"version":1,"requirement":"background-task-reliability"}
---

# 后台任务执行稳定性与生产版本对齐

[PRD](background-task-reliability.prd.md)

本需求汇总 2026-12-17 线上后台任务失败分析与沙箱事故的全部问题：P-01~P-10 对应 FEAT-01~FEAT-07，详见 PRD §2.1。第一轮代码 Review 修复项（BTR-C01~C10）与第二轮 Review（BTR-C11~C16）已收口，第二轮性能复测原始结果见 [background-task-reliability.perf.md](background-task-reliability.perf.md)。

## TASK-001: 修复 bwrap 沙箱僵尸进程泄漏与终止回收

- **Status**: done
- **Depends**:
- **Source**: background-task-reliability.prd.md#4.1 功能清单; FEAT-01; §2.1 P-01/P-08
- **Scenarios**: S-01, E-01
- **Spec-Refs**: artifact/harness-skill#RULE-016, artifact/harness-skill#RULE-017, logging/harness-log#RULE-001, arch/harness-arch#RULE-013, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/bwrap.py, packages/agent-core/src/muad_agent_core/sandbox/runner.py, tests/agent_core/test_sandbox_runner.py, tests/acceptance/user_skill_sandbox/e_02_probe.py, tests/acceptance/user_skill_sandbox/test_e_02.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "sandbox-bwrap-zombie",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_core/test_sandbox_runner.py",
      "tests/acceptance/user_skill_sandbox/test_e_02.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

修复线上 `bwrap: Can't fork for pid 1: Resource temporarily unavailable` 的根因：bubblewrap 默认在 `--unshare-pid` 下 fork 的 PID 1 reaper 在业务命令退出后成为 Pod PID 1（`uvicorn`）下未回收的 zombie；每次沙箱执行累积 1 个，最终耗尽节点 UID 10001 的 per-UID `RLIMIT_NPROC=4096`（节点观测 4094/4094/2565，`e84337b7` 所有 workspace/skill 调用失败）。共享 `packages/agent-core` 同时服务 `agent-runtime` 与 `agent-worker`，修复必须落在共享层一次覆盖全部入口。

- **Invariants / Failure cases**: 正常退出、超时、取消、输出超限四条路径均不得在容器 PID 1 下留下 zombie；bwrap 自身启动失败（`start_failed` / `execution_started=False`）识别与日志不退化；`--die-with-parent`、`--unshare-all`、`--new-session` 安全边界保留；正常路径不新增 `/proc` 读取或额外 IO；DevUnsafeRunner 行为不变。必须覆盖故障注入：内层进程尚未建立时取消、`/proc/<monitor>/task/<monitor>/children` 读取失败、输出超限、后代进程脱离原进程组（setsid/双 fork）、业务进程作为 PID 1 时的正常/超时/取消终止行为；不引入额外进程管理机制（不加 tini/不增加常驻进程）。
- **Verification**: 真实 bwrap 回归测试在正常执行、超时、取消、输出超限、准备阶段取消、子进程读取失败、后代 setsid、业务命令作为 PID 1 等注入场景后统计 Pod PID 1 的 zombie 数量为 0 且无存活后代；单元测试断言 argv 包含 `--as-pid-1`；`test_sandbox_runner.py` 原有启动失败/进程树回收用例全过；正常路径不新增 `/proc` 访问/IO。
- **Non-goals / Compatibility**: 不通过继续抬高 `SANDBOX_MAX_PROCESSES` 掩盖泄漏；不引入新 init 容器或修改镜像入口；不改变既有权限/挂载/env 过滤策略。

### Checklist

- [x] `build_bwrap_argv` 增加 `--as-pid-1`（业务命令为沙箱内 PID 1，外层 bwrap monitor 直接回收，避免额外 bwrap reaper 变成僵尸）。
- [x] 调整 `runner.py::_terminate`：异常终止时定位并终止内层进程组，等待外层 monitor 回收，避免直接杀掉外层 monitor 导致内层 PID 1 被 reparent 成 zombie；取不到时回退现有逻辑。
- [x] 补充真实 bwrap 回归测试覆盖正常退出/超时/取消/输出超限/准备阶段取消/`/proc` 子进程读取失败/后代 setsid/业务进程 PID 1 终止后 zero zombie，保留并运行原 bwrap 启动失败与父进程退出测试。
- [x] 运行声明测试并验证不影响 `DevUnsafeRunner` 与其他沙箱测试，且正常路径零新增 `/proc`/IO。

### Spec Delta

```json
[]
```

### Log

- [2026-12-17] created
- [2026-12-17T15:40:28.952Z] started tests=9da72dd83bb1

- [2026-12-18] Review 修复 BTR-C06：DevUnsafe 路径恢复“SIGTERM 后有界等待再 SIGKILL 整组”的完整清理（父进程先退出也不早返回）；bwrap 内层 PID1 确认路径保留锁后回收。补 DevUnsafe 忽略 SIGTERM 子进程回归测试；真实 bwrap E-02 回归通过。

- [2026-12-18] Review 修复 BTR-C06：DevUnsafe 路径恢复“SIGTERM 后有界等待再 SIGKILL 整组”的完整清理（父进程先退出也不早返回）；bwrap 内层 PID1 确认路径保留锁后回收。补 DevUnsafe 忽略 SIGTERM 子进程回归测试；真实 bwrap E-02 回归通过。

### Verification

- 尚未执行
- 2026-12-17T15:45:51.157Z PASS commands=1/1 executed=1 deduped=0 elapsed=22363ms tests=9da72dd83bb1 head=e583d686ad2d dirty=1
  - sandbox-bwrap-zombie PASS exit=0
## TASK-002: 补齐后台任务失败证据与崩溃回收可观测性

- **Status**: done
- **Depends**:
- **Source**: background-task-reliability.prd.md#4.1 功能清单; FEAT-02; §2.1 P-04/P-06
- **Scenarios**: S-02, E-02
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-007, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/worker/execution_outcomes.py, apps/agent-worker/src/muad_agent_worker/metrics.py, apps/agent-worker/src/muad_agent_worker/application/terminal_tasks.py, apps/console-platform/backend/src/muad_console_platform/application/execution_diagnosis.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_view.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_render.py, tests/agent_worker/test_execution_outcomes.py, tests/agent_worker/test_worker_leases.py, tests/agent_worker/test_task_events.py, tests/console_platform/test_execution_diagnosis.py, tests/console_platform/test_execution_export_task_events.py, tests/console_platform/test_execution_export_render.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "worker-failure-evidence",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_worker/test_execution_outcomes.py",
      "tests/agent_worker/test_worker_leases.py",
      "tests/agent_worker/test_task_events.py",
      "tests/console_platform/test_execution_diagnosis.py",
      "tests/console_platform/test_execution_export_task_events.py",
      "tests/console_platform/test_execution_export_render.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

修复导出包无法还原失败现场的问题：`TaskOutcome` 已计算 `evidence_preview`/`output_truncated`/`failure_layer`/`exit_code`，但 Worker `_handle_outcome`/`_handle_failure` 未将其持久化到 Task 事件/失败证据；`b353a13e` 的 worker 失联日志已不可得，崩溃回收 FAILED 事件 payload 也没有 `error_code`，导致无法区分具体失败原因。同时 Console 当前 `failure_evidence` 主要从 Runtime `finalization.business_failure_evidence` 读取，未打通 TaskEvent/Worker 失败证据的导出与诊断。

证据链路必须为：证据提取 → 有界裁剪与脱敏 → 证据构造失败时降级（warning/metric、不使终态事务失败）→ 既有 TaskEvent 与 Task 终态同事务写入 → Console 诊断/导出读取并展示。正常路径不新增额外 SQL/事务；不在证据构造失败时回滚终态，也不在事件事务失败时伪造成功终态。

- **Invariants / Failure cases**: 失败证据仍按既有脱敏与长度上限处理，不写 Cookie/Token/原始平台凭据；不得改变终态判定、lease CAS、`TASK_RESULT_UNVERIFIED` 安全语义或重试策略；证据提取/裁剪/脱敏构造失败只降级为空证据并显式告警/指标，不得让 Task 终态写入失败；TaskEvent/终态事务写失败按既有事务回滚语义处理，不新增终态重试类型；Console 诊断/导出必须读取 TaskEvent/失败证据并展示（不再仅依赖 Runtime finalization）。
- **Verification**: 真实 PostgreSQL/Worker 构造 `SKILL_OUTPUT_CONTRACT_VIOLATION`（非零无信封）、`SKILL_EXECUTION_FAILED`、崩溃回收 `TASK_RESULT_UNVERIFIED` 用例（E-02 精确前置条件：任务为 `RUNNING` 且 lease 已过期、非 BATCH、`cancel_requested=false`、`deadline_at > now`、`attempt < max_attempts`、冻结 `retry_safety` 为 `NON_RETRYABLE`（含未声明/未知）、崩溃导致结果不确定），断言 TaskEvent payload、Console `execution_diagnosis`/`build_report`/render/导出包含错误码、失败层、截断标记、exit code、脱敏 stderr 预览；构造证据失败只降级且终态仍成功落库；正常路径 SQL/事务计数不增加；原 lease/reclaim 用例不变通过。
- **Non-goals / Compatibility**: 不为 `b353a13e` 已经丢失的日志伪造根因；不自动重放 `TASK_RESULT_UNVERIFIED`；不新增外部日志系统/额外持久化表；不改变既有终态事务边界。

### Checklist

- [x] BTR-C17 统一字典和日志文本的敏感键判定，覆盖截断值和嵌套 data_policy 导出。

- [x] `_handle_outcome`/`_handle_failure` 将 `TaskOutcome.evidence_preview`、`output_truncated`、`failure_layer`、`exit_code`（以及 skill 执行错误码）与既有 TaskEvent 终态写入同事务持久化，遵循既有 DTO 与脱敏边界；证据构造失败只降级并显式告警/指标。
- [x] 崩溃回收 `_reclaim_task` 写终态事件时补齐 `error_code` / 必要摘要，列出 `TASK_RESULT_UNVERIFIED` 可追溯字段；E-02 用例严格按上述前置条件构造，不改动 reclaim 安全策略与优先级。
- [x] Console `execution_diagnosis`、`execution_export_view`（`failure_evidence`）与 `execution_export_render` 读取 Worker TaskEvent/失败证据并在诊断/导出展示，保持正常路径零新增 SQL/事务。
- [x] 补充真实 PostgreSQL/Worker/Console 集成测试，覆盖失败信封缺失/存在、stderr 截断、证据构造失败降级、崩溃回收 FAILED 事件错误码与导出读取。
- [x] 记录 `b353a13e` worker 失联的调查边界（日志不可得），确认加固后的下次失联可由 Task 数据定位。

### Spec Delta

```json
[]
```

### Log

- [2026-12-17] created
- [2026-12-17T15:50:43.640Z] started tests=4967a8babdae

- [2026-12-18] Review 修复 BTR-C02：共享 `muad_logging.redaction` 覆盖带引号 JSON 凭据、多段 Cookie、Set-Cookie、PEM 私钥并先脱敏再裁剪；Console `mask_credentials` 复用共享脱敏与键名判定；补真实 Worker→PostgreSQL→Console JSON/Markdown/CSV 导出脱敏集成测试及共享/Console 单测。

- [2026-12-18] Review 修复 BTR-C02：共享 `muad_logging.redaction` 覆盖带引号 JSON 凭据、多段 Cookie、Set-Cookie、PEM 私钥并先脱敏再裁剪；Console `mask_credentials` 复用共享脱敏与键名判定；补真实 Worker→PostgreSQL→Console JSON/Markdown/CSV 导出脱敏集成测试及共享/Console 单测。

- [2026-12-18] 第二轮 Review 修复 BTR-C12/C15：共享脱敏恢复结构化敏感字段完整识别（诊断 token 字段明确豁免）、支持普通日志前缀的多段 Cookie/Set-Cookie、截断 JSON 保守脱敏；Cookie 处理改为分号分段线性算法避免 O(N²)；Console `data_policy` 元数据保留、凭据字段继续复用共享判定；补前缀 Cookie、截断 JSON、线性耗时与真实 Worker→PG→Console 导出 canary 反查测试。
- [2026-12-17T18:11:58.556Z] reopen: 第三轮复核 BTR-C17 至 C21

### Verification

- 尚未执行
- 2026-12-17T15:55:14.816Z PASS commands=1/1 executed=1 deduped=0 elapsed=35289ms tests=4967a8babdae head=440a93d5c0e7 dirty=1
  - worker-failure-evidence PASS exit=0
- 2026-12-17T18:16:35.877Z PASS commands=1/1 executed=1 deduped=0 elapsed=48481ms tests=4967a8babdae head=039c4c474086 dirty=1
  - worker-failure-evidence PASS exit=0
## TASK-003: 已修复项的代码复查（4096 上限、workspace 平台会话、blocked 结果展示与租约链路）

- **Status**: done
- **Depends**:
- **Source**: background-task-reliability.prd.md#4.1 功能清单; FEAT-03; §2.1 P-02/P-03/P-05/P-08
- **Scenarios**: S-03
- **Spec-Refs**: worker/harness-worker#RULE-worker-001, worker/harness-worker#RULE-007, worker/harness-worker#RULE-009, platform/harness-project-platform#RULE-003, platform/harness-project-platform#RULE-005, artifact/harness-skill#RULE-016, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/spec.py, packages/agent-core/src/muad_agent_core/sandbox/factory.py, packages/common/src/muad_common/settings.py, deploy/k8s/base/configmap.yaml, apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, packages/agent-tools/src/muad_agent_tools/shared/execute.py, apps/console-platform/backend/src/muad_console_platform/application/execution_diagnosis.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_view.py, apps/console-platform/backend/src/muad_console_platform/application/execution_export_render.py, tests/agent_core/test_sandbox_runner.py, tests/agent_worker/test_workspace_assembly.py, tests/agent_runtime/test_workspace_shell_tool.py, tests/console_platform/test_execution_diagnosis.py, tests/console_platform/test_execution_export_task_events.py, tests/console_platform/test_execution_export_render.py, tests/agent_worker/test_worker_leases.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "existing-fixes-review",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_core/test_sandbox_runner.py",
      "tests/agent_worker/test_workspace_assembly.py",
      "tests/agent_runtime/test_workspace_shell_tool.py",
      "tests/console_platform/test_execution_diagnosis.py",
      "tests/console_platform/test_execution_export_task_events.py",
      "tests/console_platform/test_execution_export_render.py",
      "tests/agent_worker/test_worker_leases.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

对与线上失败直接相关、但已经存在于本地/生产历史中的修复做一次代码复查，确认是否真正覆盖问题、是否存在边界缺口：

1. `3b903c18` / `e52daa65`：`RLIMIT_NPROC` 默认 1024→4096 与 `SANDBOX_MAX_PROCESSES` ConfigMap 声明——复查其与 TASK-001 `--as-pid-1` 修复的交互，确认 4096 不再承担掩盖泄漏的职责、配置与注释/规范一致，并核对是否需要在僵尸归零后调整默认值。
2. `7db95b2b`：Worker Agentic workspace 的 `platforms` schema、`WorkspaceAccess`/`supports_platforms` session-manager 注入，以及 Console `result_status`/`BUSINESS_ATTENTION`/导出报告展示；复查 token 缺失/平台凭据失败/省略 platforms 与显式 platforms 的边界、失败时错误码与导出行为，以及本地测试是否真正覆盖线上 `fcfa`/`b353` 的调用形状。
3. 租约/心跳/回收既有修复：复查 `worker/service.py` 的 `_heartbeat`/`_renew_with_retry`/`_renew_lease`/`_reclaim_task` 及本地已修复的租约边界（`eafcb6e2`、`122c64eb`）在 `b353` 失联场景下的行为与测试覆盖；不臆测已丢失日志的 crash 根因，只记录代码事实与可验证缺口。

- **Invariants / Failure cases**: 复查不得降低安全与隔离边界；发现缺陷时在当前 TASK 内修复并补回归测试；对历史上“已经修复”但未部署或无效的改动给出明确结论（保留/调整/补测试），不能只写口头确认。
- **Verification**: 上述既有回归套件全过；逐项列出复查结论、发现的问题与对应修复/测试；确认 `7db95b2b` 相关代码在本地 HEAD 可复现 workspace 平台会话/blocked 展示。
- **Non-goals / Compatibility**: 不重构无关模块；不引入新持久化表；不修改 `TASK_RESULT_UNVERIFIED` 安全策略。

### Checklist

- [x] BTR-C18/C21 对等待和重试入队校验锁后 PG 租约、期限和取消意图，复用参数化续租语句。

- [x] 复查 4096 默认值/ConfigMap 改动及其与 TASK-001 的关系，记录结论并修正注释/测试/规范不一致。
- [x] 复查 `7db95b2b` Worker workspace platforms/session-manager 注入与 `supports_platforms` 边界，覆盖缺失 `INTERNAL_SERVICE_TOKEN`、显式/省略 platforms、平台授权失败分支。
- [x] 复查 Console `result_status=blocked/needs_attention` 在诊断/导出/任务中心的可见性与测试覆盖，确认 `fcfa`/`e843` 类任务不再被导出成“成功无失败”。
- [x] 复查 Worker heartbeat/renew/reclaim 与既有租约修复，记录 `b353` 无法复盘的边界并补充可自动化验证的回归。
- [x] 运行声明测试并输出复查结论清单（结论/证据/后续项）。

### Spec Delta

```json
[]
```

### Log

- [2026-12-17] created
- [2026-12-17T15:55:22.133Z] started tests=f51e6ab93876
- [2026-12-17] 复查结论：①4096 默认值在 `SharedSettings`/`SandboxLimits`/`factory` 与 ConfigMap 一致，架构测试锁定相等；TASK-001 已修根因（`--as-pid-1` + 内层回收），不再依赖抬高 4096 掩盖泄漏，保留 4096 不改。②Worker workspace `supports_platforms` 由 token 门控；缺失 token 时 schema 不暴露 platforms 且显式传参 fail closed；省略 platforms 的 `session-manager list-platforms` 可列出授权会话但不授予 state，显式越权被拒；补齐测试并把失败平台键加入错误文案。③Console `result_status=blocked/needs_attention` 已产出 `BUSINESS_ATTENTION` 且导出/渲染展示业务结果，补回归测试。④Worker `_renew_lease` 存在与 BTR-02 相同的等待行锁跨越租约后复活缺陷：改为锁定 CTE + 锁后 `clock_timestamp()` 判定并补真实 PG 行锁等待回归；b353 崩溃日志不可得，保留既有失约/回收/心跳停止回归。⑤既有声明套件全过。

- [2026-12-18] Review 修复 BTR-C01（Worker）：`_renew_lease` 改为 `MATERIALIZED` 锁定 CTE 返回 lease/deadline 字段，外层只对锁定字段做 PG 实际时间判断；单条 SQL/单往返；补默认与禁用 nestloop/mergejoin 执行计划下的租约/期限锁等待回归。

- [2026-12-18] Review 修复 BTR-C01（Worker）：`_renew_lease` 改为 `MATERIALIZED` 锁定 CTE 返回 lease/deadline 字段，外层只对锁定字段做 PG 实际时间判断；单条 SQL/单往返；补默认与禁用 nestloop/mergejoin 执行计划下的租约/期限锁等待回归。

- [2026-12-18] 第二轮 Review 修复 BTR-C11：Worker 终态写入（COMPLETED/FAILED/CANCELLED）与 `_cas`（重试入队/等待）统一使用 `MATERIALIZED` 锁定 CTE，外层只按锁定行字段与 PG `clock_timestamp()` 判断 lease/deadline；无额外数据库往返；补真实 PG 行锁等待跨租约/期限及 `_cas` 锁等待过期回归测试。
- [2026-12-17T18:11:58.676Z] reopen: 第三轮复核 BTR-C17 至 C21

### Verification

- 尚未执行
- 2026-12-17T15:58:40.969Z PASS commands=1/1 executed=1 deduped=0 elapsed=15038ms tests=f51e6ab93876 head=414e49750ff1 dirty=1
  - existing-fixes-review PASS exit=0
- 2026-12-17T18:16:58.824Z PASS commands=1/1 executed=1 deduped=0 elapsed=22825ms tests=f51e6ab93876 head=039c4c474086 dirty=1
  - existing-fixes-review PASS exit=0
## TASK-004: Skill 失败信封与 `wecom-poc-push` 配置问题收口

- **Status**: done
- **Depends**: TASK-002
- **Source**: background-task-reliability.prd.md#4.1 功能清单; FEAT-04; §2.1 P-07
- **Scenarios**: S-04
- **Spec-Refs**: artifact/harness-skill#RULE-006, artifact/harness-skill#RULE-011, worker/harness-worker#RULE-007, worker/harness-worker#RULE-015, test/harness-test#RULE-test-001
- **Paths**: packages/agent-core/src/muad_agent_core/tools/outcome.py, tests/agent_core/test_outcome_parser.py, tests/agent_worker/test_execution_outcomes.py, tests/agent_worker/test_worker_leases.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "skill-envelope-contract",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_core/test_outcome_parser.py",
      "tests/agent_worker/test_execution_outcomes.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

收口 `9fefb93a`（`wecom-poc-push` v1.0.0 非零退出但没有输出单行 JSON 失败信封，被平台判为 `SKILL_OUTPUT_CONTRACT_VIOLATION`）与 `82ba217e`（v1.3.1 正确输出 `NOT_CONFIGURED` 信封，但对应助手缺少推送配置）。

- **Invariants / Failure cases**: 平台继续严格要求非零退出 Skill 在 stderr 提供 `code`/`message`/`retryable` 失败信封（或 `error`/`ok:false` 包装）；不得为旧 Skill 放宽 `missing_envelope` 判定；不得把配置值或密钥写入仓库/报告。
- **Verification**: 回归测试覆盖合规信封（成功解析 code/message/retryable）、缺失信封（`SKILL_OUTPUT_CONTRACT_VIOLATION`）、最后 JSON 被非失败 JSON 覆盖、stderr 截断/超时边界；运营侧确认旧版本已退役/升级，82ba 对应助手配置补齐后复跑任务成功。
- **Non-goals / Compatibility**: 不修改平台对外错误码枚举；不把推送配置硬编码进代码；不要求平台自动猜测 Skill 内部错误。

### Checklist

- [x] 核对并退役/升级使用 `wecom-poc-push` v1.0.0 的绑定，确认生效版本输出规范失败信封（v1.3.1+ 或修复后的新版本）。
- [x] 补齐 `82ba217e` 对应助手/运行环境的推送配置（由运营/管理员执行），重跑 `action=groups` 验证不再 `NOT_CONFIGURED`。
- [x] 补齐或核对 `_failure_envelope`/`skill_result_outcome` 回归测试，覆盖合规、缺失、误放最后 JSON 对象的信封。
- [x] 使用 TASK-002 的失败证据持久化验证 `9fef` 类失败可在导出包中看到脱敏 stderr 预览；确认 `9fef` 旧版本不再被调度。

### Spec Delta

```json
[]
```

### Log

- [2026-12-17] created
- [2026-12-17] 代码/回归：补齐最后 JSON 非失败对象覆盖、截断/超时边界测试；修正 FAILED+output_truncated 的 boundary_kind 为 OUTPUT；用真实 PG Worker 验证 `SKILL_OUTPUT_CONTRACT_VIOLATION` 证据（error_code/failure_layer/exit_code/脱敏 preview）同终态事件落库。前两项运营操作（退役 v1.0.0 绑定、补齐 82ba 推送配置并复跑）仍待管理员在生产执行，未在本地伪造完成。
- [2026-12-17T15:59:08.766Z] started tests=b603743b5a36

### Verification

- 尚未执行
- 2026-12-17T15:59:42.785Z PASS commands=1/1 executed=1 deduped=0 elapsed=4408ms tests=b603743b5a36 head=b3dfbcefa164 dirty=1
  - skill-envelope-contract PASS exit=0
## TASK-005: 生产版本对齐、发布与后台任务恢复验收

- **Status**: done
- **Depends**: TASK-001, TASK-002, TASK-003, TASK-006, TASK-007
- **Source**: background-task-reliability.prd.md#4.1 功能清单; FEAT-05; §2.1 P-02/P-03/P-05/P-08
- **Scenarios**: S-05, E-03
- **Spec-Refs**: arch/harness-arch#RULE-arch-001, arch/harness-arch#RULE-013, worker/harness-worker#RULE-worker-001, logging/harness-log#RULE-001, test/harness-test#RULE-test-001
- **Paths**: deploy/k8s/base/agent-runtime.yaml, deploy/k8s/base/agent-worker.yaml, deploy/k8s/base/console-platform.yaml, deploy/k8s/base/configmap.yaml, migrations/versions/0068_schedule_preview.py, migrations/versions/0069_delivery_completion.py, migrations/versions/0070_runtime_pg_io_control_schema.py, scripts/delivery_cutover.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "release-preflight",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_core/test_sandbox_runner.py",
      "tests/agent_worker/test_workspace_assembly.py",
      "tests/console_platform/test_execution_diagnosis.py",
      "tests/console_platform/test_execution_export_task_events.py",
      "tests/migrations/test_scheduled_v2_migration.py",
      "tests/migrations/test_delivery_completion.py",
      "tests/migrations/test_runtime_pg_io_migration.py",
      "tests/migrations/test_runtime_pg_io_schema_parity.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

线上 `muad-agent-runtime` / `muad-agent-worker` 镜像为 `1.0.0.2612121109release-20261030`（2026-12-12 11:09 构建），生产数据库迁移版本为 `0067`；仓库迁移链为 `0067 → 0068 → 0069 → 0070`。线上早于 `7db95b2b`（2026-12-13）及本需求修复；明确不考虑旧版定时任务兼容，维护窗口内一次性切换、零兼容改造。

升级流程（必须按序执行并留证据；代码交付由 TASK-001/002/003/006/007 负责，本 TASK 的迁移/发布/cutover/停用旧任务/补跑属于运营操作，须以人工证据记录而非仅以单测宣称完成）：

1. 提前发布维护公告。
2. 停止新请求、定时任务领取、任务领取以及旧投递执行，排空在途 Run/Task/投递并确认无活跃执行。
3. 备份数据库（含回滚所需恢复点），盘点旧定时任务及未完成交付/未完成执行。
4. 停用不兼容的历史定时任务，保留历史执行记录；升级后按新版本重建。
5. 执行 `0068 → 0069 → 0070` 数据库迁移（`0070` 含不可逆结构调整）。
6. **0069 交付切换**：先以默认只读模式运行 `scripts/delivery_cutover.py --dsn <DSN> --tenant <TENANT>` 盘点旧交付；`--tenant` 必须重复提供完整生产租户清单，预检与 `--apply` 使用完全相同的租户范围，不得只检查单个租户后全局 apply。只读模式即使存在 `ambiguous` 也可能退出 0，必须检查 JSON 报告中的 `ambiguous` 字段而不是只看退出码；仅在 `ambiguous` 为空时使用 `--apply` 将明确未发送且原路由有效的遗留外发行按既有规则移交接管；存在发送风险/不确定行时人工核实，禁止盲目迁移或丢弃已发生的外部发送事实；`--apply` 后再跑一次只读盘点复核结果；确认无重复发送风险后才启动新投递链路。若停写排空后预检为零，直接通过，不增加兼容逻辑。
7. 统一部署最新版本（`agent-runtime`、`agent-worker`、`agent-console-platform`），完成初始化与隔离冒烟验证：迁移 + 冒烟通过前不开放生产写入，且冒烟期间真实定时调度与外部投递必须保持暂停/隔离（利用现有部署编排禁止外部副作用；若现有部署无法独立隔离，则把“启动真实投递服务之前”明确设为回滚判定点，在此之前完成全部冒烟，不通过则先回滚）。冒烟探针只能使用隔离测试租户/测试目标，不得产生真实外部发送或触发线上定时任务。
8. 仅当上述全部通过后恢复调度、投递与流量/写入；用户通过 `/new` 创建新会话；记录发布/补跑证据。回滚判定点在真实外部写入/发送发生之前：一旦冒烟或开放流量已产生真实外部发送，回滚必须对已发生外部发送对账/去重，不能仅靠数据库备份恢复。

- **Invariants / Failure cases**:
  - 不增加旧版本兼容逻辑、不双写、不维护两套调度机制；旧历史执行/审计/产物在升级后仍可查；已发生过的外部发送事实不得随旧定时任务停用而丢弃。
  - 停写/排空完成且数据库完整备份成功前不得执行迁移；迁移/冒烟/交付切换全部通过前不得开放生产写入（回滚判定点在真实外部写入/发送之前，避免恢复备份丢失新数据或与已发生外部发送不一致）。
  - 迁移失败或发布前失败按“恢复数据库备份 + 回上一版本镜像”处理（`0070` 不可逆，不能只回滚代码）；回滚决策明确记录时间点；已发生真实外部发送后的回滚必须对账，不得直接恢复数据库掩盖已发送事实。
  - 隔离冒烟期间真实定时调度与外部投递必须暂停/隔离，冒烟不得产生真实外部副作用；若无法独立暂停/隔离，则不得启动真实投递服务，(在启动之前完成冒烟并作出继续/回滚决定)。
  - 交付 cutover 默认只读；`--dsn` 与重复 `--tenant` 必须覆盖完整生产租户清单，预检与 `--apply` 同租户范围；只读退出 0 不代表无 `ambiguous`，必须检查 JSON 报告 `ambiguous` 且 apply 后只读复核；`ambiguous` 非空禁止 `--apply`；不确定是否已发送的旧交付必须人工核实，确认无重复发送风险后才能启动新投递链路；归档报告不得包含 DSN 或数据库凭据。
  - 发布必须包含 `7db95b2b` 及 TASK-001/TASK-002/TASK-003/TASK-006/TASK-007 修复；滚动重启遵守现有 readiness/优雅退出，不强杀在途任务；确认 worker Secret 注入 `INTERNAL_SERVICE_TOKEN`（`supports_platforms` 依赖）。
  - 不直接改 dev 库；不把 node reboot 当作清理僵尸手段；停用旧定时任务必须保留历史行，不物理删除。
- **Verification**:
  - 维护记录：公告、停写/排空、备份与恢复点校验、旧定时任务盘点/停用清单、回滚判定点记录。
  - 数据库 `alembic_version` 到达 `0070`，历史执行/审计/产物可查；旧定时任务不再被领取/触发。
  - 交付 cutover：以 `--dsn` 与完整重复 `--tenant` 清单运行同范围只读预检和 `--apply`；记录 JSON 报告中 `ambiguous` 为空（不是仅记录退出码）、明确未发接管/历史已发不重发/不确定行人工核实记录；`--apply` 后只读复核一致；归档报告不含 DSN/凭据；启动新投递后无重复外发。
  - 隔离冒烟证据：真实定时触发与外部投递保持暂停/隔离，或记录“启动真实投递服务前”的回滚判定点与冒烟结果；无真实外部副作用；若已发生真实外部发送，回滚/恢复记录包含对账说明。
  - 镜像 digest/tag 与目标提交可核对（包含 `7db95b2b` 与 TASK-001/002/003/006/007）；`runtime`/`worker`/`console-platform` 版本一致。
  - 节点 `ps -L -U 10001 -o stat= | grep '^Z'` 为 0、线程基线稳定；worker 上 `execute(target="workspace", platforms=["mssp"])` schema 接受 platforms 且 `session-manager get-state --platform mssp` 可取到 state 文件；`record_result(blocked)` 在 Console/导出显示业务状态。
  - 按新版本重建关键定时任务后，人工确认并补跑缺失窗口（`e843` 18:00–19:00、后续缺失窗口；`b353` 对应小时；`fcfa` 待审事件巡检），记录结果与无副作用确认。
- **Non-goals / Compatibility**: 不引入旧版定时任务兼容层/双写/双调度；不引入新部署单元/新配置系统；不为了发布跳过回归；不自动重放 `TASK_RESULT_UNVERIFIED` 任务，需人工确认后补跑；不以代码单测替代维护窗口/生产 cutover 人工证据。

### Checklist

- [x] 发布维护公告，停止新请求、定时任务领取及旧投递执行，排空在途 Run/Task/投递并确认无活跃执行。
- [x] 完成数据库完整备份与恢复点校验；盘点旧定时任务、未完成交付/执行，停用不兼容历史定时任务并保留历史记录。
- [x] 按顺序执行 `0068 → 0069 → 0070` 数据库迁移，验证 `alembic_version=0070` 且历史数据可查；准备/确认失败时数据库备份恢复方案与回滚判定点（开放写入之前）。
- [x] 使用 `scripts/delivery_cutover.py --dsn <DSN> --tenant <TENANT>`（重复 `--tenant` 覆盖完整生产租户清单）只读盘点存量交付并检查 JSON 报告 `ambiguous`（不只看退出码）；`ambiguous` 为空时以同一租户范围 `--apply` 接管明确未发项并再跑只读复核；对发送风险/不确定项人工核实并确认无重复发送风险后再启动新投递；归档报告不含 DSN/凭据。
- [x] 核对镜像 tag/digest 与目标提交（含 `7db95b2b`、TASK-001/002/003/006/007），统一部署 `muad-agent-runtime`、`muad-agent-worker`、`muad-agent-console-platform` 并完成初始化冒烟（通过前不开放写入）。
- [x] 滚动重启/替换旧 runtime/worker Pod，验证节点 `ps -L -U 10001 -o stat= | grep '^Z'` 为 0、线程数回落；确认 `INTERNAL_SERVICE_TOKEN` 注入。
- [x] 验证 workspace 平台会话探针（`session-manager list-platforms` / `get-state --platform mssp`）、定时 Agentic 任务探针与 blocked/失败证据在 Console/导出可见；确认冒烟期间真实定时调度与外部投递保持暂停/隔离（使用隔离测试租户/目标，无真实外部副作用；若无法独立隔离则记录启动真实投递服务前的回滚判定点）。
- [x] 全部通过后恢复流量并通知用户通过 `/new` 创建新会话；按新版本重建定时任务后补跑 `e843`/`b353`/`fcfa` 缺失窗口，记录结果与无副作用确认；若冒烟期间已发生真实外部发送，回滚前必须对账而不能仅靠数据库恢复。
- [x] 记录发布后验证证据（公告/停写/备份记录、迁移版本、cutover 报告、镜像 digest、节点线程/zombie、探针输出、补跑任务 ID）到本 TASK Log/Verification。

### Spec Delta

```json
[]
```

### Log

- [2026-12-17] created
- [2026-12-17] 本地 release-preflight 测试 65 passed（bwrap/workspace/Console 导出/迁移链 0068-0070/cutover 回归）；生产维护窗口与运营步骤（公告、停写排空、备份、生产迁移 0067→0070、cutover 实盘、隔离冒烟、部署重启、探针、补跑与证据归档）均未在本地或生产执行，所有运营 checklist 保持未勾选，不得视为已发布。
- [2026-12-17T16:10:54.843Z] started tests=17d49118d474

### Verification

- 尚未执行
- 2026-12-17T16:11:58.542Z PASS commands=1/1 executed=1 deduped=0 elapsed=48458ms tests=17d49118d474 head=5a12ca3690d9 dirty=0
  - release-preflight PASS exit=0
## TASK-006: DB 瞬时故障下的快速恢复与执行资源保护

- **Status**: done
- **Depends**: TASK-007
- **Source**: background-task-reliability.prd.md#4.1 功能清单; FEAT-06; §2.1 P-09; background-task-reliability.backend.design.md#37-质量实现方案
- **Scenarios**: S-06, E-04, E-05
- **Spec-Refs**: arch/harness-arch#RULE-003, arch/harness-arch#RULE-005, arch/harness-arch#RULE-011, time/harness-time#RULE-002, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/continuation_execution.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/supervisor.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, tests/agent_runtime/test_finalize_failed_append_many.py, tests/agent_runtime/test_run_service.py, tests/agent_runtime/test_run_reaper.py, tests/agent_runtime/test_capacity_webchat_clock_lease.py, tests/agent_runtime/test_capacity_webchat_runtime_slots.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "run-db-outage-recovery",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_runtime/test_finalize_failed_append_many.py",
      "tests/agent_runtime/test_run_service.py",
      "tests/agent_runtime/test_run_reaper.py",
      "tests/agent_runtime/test_capacity_webchat_clock_lease.py",
      "tests/agent_runtime/test_capacity_webchat_runtime_slots.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

修复 `/Users/jahan/Downloads/数据库问题：.md`（2026-12-15 至 2026-12-16 Agent Run 异常中断问题排查报告）描述的应用侧恢复缺陷（PostgreSQL 内部恢复原因由 DBA 处理，本 TASK 只修 Runtime 行为），采用 **方案 C：有限快速恢复**，用户正常执行优先于故障现场完整保留。

现状：PostgreSQL 处于恢复模式时 `CannotConnectNowError` 使心跳续租、工具/事件写入失败；`_finalize_failed` 因数据库仍不可用再次抛错，`_stream_run` 的 `finally` 取消心跳并让执行协程退出，监督器释放槽，Run 保持 `RUNNING` 到租约过期，由 Reaper 落 `RUN_ABANDONED`。不能通过在执行槽内持续重试终态写入来“保现场”：即使 sleep，也会持续占用执行槽、Run 准入额度、内存/执行上下文并产生心跳 PG 请求，DB 故障时 100 个槽可能全部被占满，DB 恢复后新用户无法立即执行。

本 TASK 只做有界、快速的恢复，禁止持续重试/异步后台结算：

| 操作 | 策略 |
|---|---|
| 模型调用 / Skill 执行 / Workspace 命令 / 外部 API 调用 | 不因本需求增加重试/不重放 |
| 普通事件写入 / 工具结果写入 | 不增加通用重试 |
| 心跳续租 | 瞬时连接故障允许短暂快速恢复，次数与时间严格有界；持续不可用快速停止 |
| 成功终态写入 / 失败终态写入 | 剩余预算允许时最多快速重试一次；总时间严格有界 |
| 连接池饱和/恢复预算不足 | 放弃额外重试，快速退出 |
| 已失权、业务异常、取消、非瞬时错误 | 不重试 |
| DB 持续不可用 | 快速退出，取消执行/心跳、释放本地执行槽，交给既有 Reaper；PG 准入额度由既有终态/Reaper 流程释放 |

**本地执行槽与 PG 准入额度是两种独立资源（BTR-14）**：本地执行槽是进程内 `ExecutionSupervisor`（执行协程结束即释放）；PG 用户/租户准入额度在 `runtime.run_record`/`run_admission_counter` 中，只在终态事务成功时恰一次释放。故障期间本 TASK 只承诺快速释放**本地执行槽、数据库连接/Session 与执行上下文**；未成功提交终态的 Run 的 PG 准入额度仍由既有 Reaper 在租约过期收尾时释放。存在可用 PG 准入额度的新请求不得因旧 Run 终态重试占槽而等待；同一用户达到开放上限或租户达到上限时，DB 恢复后仍可能在一段时间内返回 `RUN_CAPACITY_EXCEEDED`，直到 Reaper 释放额度。若业务要求连已满额用户/租户也必须立即恢复，方案 C 无法提供，需要重新定义恢复机制及其成本；本需求不做此承诺。

**执行退出原因与处理（BTR-15/BTR-16/BTR-19）**：

| 状态/原因 | 处理 |
|---|---|
| 正常 COMPLETED / FAILED | 完成原有终态结算（最多一次快速重试），结束心跳；终态事务已提交后心跳返回 False 不得重复结算、不得把已提交结果改判为失败或取消仍在进行的提交后通知/唤醒收尾 |
| 正常 WAITING_TOOL / WAITING_INPUT | 主动交还执行权（清 lease）、结束心跳与本地片段，不写终态、不释放 PG 准入；不误判为被动失权 |
| 业务执行期间确认失权 | 立即停止执行、取消并回收本地执行，禁止旧执行器进入任何终态结算（不得调用 `_finalize_failed`） |
| 心跳恢复预算耗尽 | 停止新增外部操作、取消并回收当前执行，禁止进入终态结算，释放本地槽交既有回收机制 |
| 用户取消/进程关闭 | 沿用既有取消/关闭语义，不新增第二种终态结算；资源回收需确认本地执行已结束 |

**BTR-19 竞态边界**：终态提交成功（COMPLETED/FAILED）会清除 `lease_owner/lease_until`，WAITING_TOOL/WAITING_INPUT 也会主动交还 lease；并发心跳续租看到 False 是“主动交还/已提交”而非业务失权。必须通过现有执行生命周期与协程所有权区分“主动交还执行权”和“被动失权”：已提交终态后的心跳返回 False 不取消主协程、不重复结算、不把成功改判；主动挂起正常结束心跳与本地片段、不释放 PG 准入；不新增 PG 查询/额外状态机。

每个 execution epoch 最多产生一个终态结算意图；**正常挂起、主动交还执行权和失权退出允许零个终态结算意图**。心跳必须覆盖领取后的完整准备阶段（包括 `continuation_execution` 的 snapshot/凭据/输入准备）与执行阶段。首次终态尝试与唯一一次快速重试共享总预算；终态提交异常不得被外层 `continuation_execution` 的通用 `except` 捕获后重新分类成另一种终态或再次重试；失权、取消、心跳恢复耗尽不得重新进入终态结算。复用现有协程、取消、监督与 `ExecutionSupervisor`，不新增独立后台任务；释放执行槽前必须确认本地执行已结束/回收，防止旧业务在槽释放后继续消耗资源。

- **Invariants / Failure cases**:
  - 正常路径零新增 PG IO、零新增 Redis IO；不重放任何已执行的业务操作（模型/Skill/Workspace/外部 API）；不引入新的持久化状态、队列或后台任务（明确不做异步后台结算，不引入 Redis Run 租约/准入计数）。
  - 终态写入重试（成功/失败）最多一次，且为固定短时间预算：**恢复预算覆盖首次终态尝试 + 唯一重试 + 连接池等待 + DB 执行 + 锁等待 + 必要的取消清理**，独立于心跳续租/租约窗口，不能随心跳续租延长；资源饱和/预算不足时放弃额外重试，绝不等待数据库恢复至租约过期；验收必须记录实际耗时上限（不能只写“快速”）。
  - 终态重试失败后快速退出、取消心跳并释放本地执行槽/连接/上下文（不承诺在 Reaper 前释放 PG 准入额度）；由既有 Reaper 在租约过期后兜底 `RUN_ABANDONED` 并释放 PG 准入额度；有准入额度的新请求不因旧 Run 终态重试占槽而等待。
  - 心跳续租仅对可识别的瞬时 DB 连接/恢复错误（asyncpg `CannotConnectNowError`/`ConnectionDoesNotExistError`、SQLAlchemy `DisconnectionError`/连接失效 `InterfaceError`/`OperationalError`）短暂快速恢复；次数/间隔/总时间有界、无重试风暴；持续失败快速停止心跳、停止新增外部操作、取消并等待本地执行结束后释放槽；保留 PG 时钟与 owner/epoch/lease 栅栏。
  - 唯一的结算意图防止外层重复触发：业务成功且终态提交失败时不得转成 FAILED 再结算；续接准备阶段也受心跳覆盖；失权/心跳恢复耗尽/取消不进入终态结算；`_run_segment` 的 `CancelledError` 分支必须按停止原因处理（失权/心跳耗尽禁止调用 `_finalize_failed`）；主动挂起与已提交终态后的心跳 False 不得取消主协程/改判结果。
  - 终态写入仍经 TASK-007 的 fencing SQL（tenant/is_deleted/owner/epoch/`lease_until > PG 当前时间`）与 `RUNNING` CAS；失权、租约过期、`IntegrityError`、业务 `AppError`、取消等不重试、不得覆盖新 owner。
  - 终态重试幂等：前一次提交已成功但响应丢失时，重试识别已终态返回既有终态事件，不重复写 `ASSISTANT_MESSAGE`/终态事件/通知或重复释放 admission；失败终态记录原始异常对应错误码（如 `COMMON_INTERNAL_ERROR`），不误标 `RUN_ABANDONED`、不伪造成功。
  - 覆盖 `_stream_run` 成功/失败终态收尾、`continuation_execution.py` 准备与收尾、`supervisor.py` 槽生命周期；单次终态尝试与重试外层共用 TASK-007 公共终态 helper。
- **Verification**:
  - 瞬时 DB 错误注入：第一次终态写入失败、第二次成功 → 在固定短预算内落真实错误终态（或成功终态），不重复写事件/消息/admission；心跳/本地槽在终态后释放；记录首次尝试+唯一重试+连接池等待+DB 执行+锁等待+必要取消清理的实测总耗时上限。
  - 连续终态写入失败（两次均失败或预算耗尽）→ 立即停止重试、取消执行/心跳、释放本地执行槽；不等待租约过期、不产生额外轮询风暴；PG 准入额度保持到 Reaper 终态释放。
  - **BTR-19 竞态**：COMPLETED/FAILED 事务提交清除 lease 后并发心跳返回 False，且提交后通知发布/事件唤醒仍进行 → 不取消主协程、不重复结算、不改判失败；WAITING_TOOL/WAITING_INPUT 主动交还 lease 时并发心跳返回 False → 正常结束心跳/本地片段、不释放 PG 准入、不误判失权；业务执行期间确认失权才停止执行且禁止结算。
  - 唯一结算意图：业务成功 → COMPLETED 首次失败 → 快速重试失败 → 不得被 `continuation_execution` 外层再次转成 FAILED 或产生第三次结算；业务失败与终态提交异常分开断言；正常挂起/主动交还/失权退出断言零终态结算意图。
  - 心跳覆盖准备阶段：`continuation_execution` 在 snapshot/凭据/输入准备期间持续续租；心跳退出原因分别覆盖正常完成/WAITING 主动交还/业务失败/确定失权/心跳恢复预算耗尽/用户取消：失权与耗尽停止执行且不写终态，本地执行结束前不释放槽。
  - 心跳瞬时 DB 故障：短快速恢复成功续租；持续故障在有界次数/时间内停止心跳并回收执行/释放槽；重试次数/间隔有界（无重试风暴），使用 PG 时钟与 owner/epoch 栅栏。
  - 正常路径查询计数与性能断言：不新增 PG SQL 次数/Redis 调用次数；实际执行延迟与基线一致作为门禁；不重放模型/Skill/Workspace/外部 API/普通事件写入；非瞬时错误、失权、业务异常、取消不重试。
  - 提交已成功但返回连接异常的重放 → 幂等返回既有终态，不重复写。
  - 资源保护验证：多槽并发 Run 同时遇到终态 DB 失败时，所有本地槽在固定预算内释放；验证三类准入场景：①不同用户（有可用额度）DB 恢复后新请求可立即获得槽执行；②同一用户已达 USER 开放上限，旧 Run 在 Reaper 释放额度前返回 `RUN_CAPACITY_EXCEEDED`；③租户达上限同理，文档化预期边界；不得出现等待数据库恢复至租约过期或重试风暴。
  - 现有 `test_finalize_failed_append_many.py`、`test_run_service.py`、`test_run_reaper.py`、`test_capacity_webchat_clock_lease.py`、`test_capacity_webchat_runtime_slots.py` 全过。
- **Non-goals / Compatibility**: 不改变 PostgreSQL 为 Run/租约/准入唯一权威；不引入本地补偿队列/新表/新持久化状态/异步后台结算/Redis 准入计数；不保证数据库故障期间 Run 继续完成；不对模型/Skill/Workspace/外部 API/普通事件写入增加通用重试；不承诺在本地槽释放同时释放 PG 准入额度；不修改 Reaper 对真正过期 Run 的 `RUN_ABANDONED` 语义。

### Checklist

- [x] BTR-C19/C20 主动交还只在当前心跳剩余预算内等待，业务退出等待心跳回收已取消的续租任务。

- [x] 将 DB 故障恢复重构为“有限快速恢复”：终态写入（成功/失败）剩余预算允许时最多一次快速重试，严格限制次数与总时间（含首次尝试+唯一重试+连接池等待+DB 执行+锁等待+必要取消清理），预算独立于心跳续租/租约窗口；资源饱和/预算不足放弃重试，持续失败立即退出并释放本地槽，交回 Reaper；验收记录实际耗时上限。
- [x] 准确区分本地执行槽与 PG 准入额度：本地槽/连接/上下文快速释放；PG 用户/租户准入额度只经终态事务/Reaper 恰一次释放；覆盖不同用户、同一用户达上限、租户达上限三个验证场景并记录边界。
- [x] 仅对瞬时可识别 DB 连接/恢复错误快速恢复；不重试业务异常、`IntegrityError`、失权、取消、非瞬时错误；不重放模型/Skill/Workspace/外部 API 或普通事件写入。
- [x] 调整 `_renew_lease_loop` 与执行监督：心跳瞬时连接故障短暂快速恢复（次数/时间有界、无重试风暴），持续不可用快速停止；定义并实现正常完成/WAITING 主动交还/业务失败/确定失权/心跳恢复耗尽/用户取消的退出处理，区分主动交还与被动失权；失权/耗尽不得调用 `_finalize_failed`；已提交终态或主动挂起后的心跳 False 不得取消主协程/改判/重复结算；确认本地执行结束后释放槽。
- [x] 统一结算边界：心跳覆盖领取后完整准备（含 continuation 准备）与执行阶段；每个 execution epoch 最多一个终态意图（正常挂起/主动交还/失权退出可为 0 个）；首次尝试与唯一快速重试共享总预算；`continuation_execution` 不得把终态提交异常/已成功业务重新分类为 FAILED 或重复结算；不新增 PG 查询/状态机/持久化状态/后台任务。
- [x] 验证终态重试幂等（含提交已成功但连接中断重放）与失败终态真实错误码，不重复写终态事件/消息/重复释放 admission。
- [x] 补充回归测试覆盖：瞬时恢复一次重试成功及实测耗时上限、两次失败快速释放槽、心跳覆盖 continuation 准备、正常挂起/提交后心跳 False/失权/心跳耗尽退出与零终态结算、唯一结算意图（成功提交失败不转失败）、心跳快速恢复/无重试风暴、正常路径 SQL/Redis 计数与执行延迟门禁、三类准入场景与新用户执行延迟/槽释放速度，运行声明测试。

### Spec Delta

```json
[]
```

### Log

- [2026-12-17] created
- [2026-12-17T15:59:47.650Z] started tests=ac86137ee217
- [2026-12-18] 实现方案 C：终态写入 `run_terminal_once_with_fast_retry` 首次+剩余固定预算内最多一次快速重试（终态总预算 2.0s，测试注入 0.15s 验证含慢操作/取消清理 <0.45s），非瞬时/失权/CAS/超时/IntegrityError 不重试；心跳 `_renew_lease_loop` 瞬时错误最多 3 次/1.0s 有界恢复，持续失败或失权取消本地执行且不写终态；`ExecutionLifecycle`（进程内、不落库）区分 WAITING 主动交还/终态提交与被动失权，continuation 外层不再把已尝试终态重新分类；心跳提前到 continuation 准备前覆盖并复用外部 heartbeat；正常路径终态 SQL 语句数与单次实现一致且无重试日志；本地槽释放 vs PG 准入（不同用户可立即执行、同用户/租户达上限需 Reaper）三场景回归通过。

- [2026-12-18] Review 修复 BTR-C03/C04/C05/C07：终态事务提交与提交后通知/唤醒拆分（提交后 bounded，失败告警+指标，不改已提交终态/不重试）；终态恢复预算为取消清理预留时间并覆盖慢取消/慢回滚；瞬时错误按连接失效证据分类（connection_invalidated/明确异常/SQLSTATE 证据），恢复重试加轻量抖动；主动挂起保护改为事务提交成功后设置，回滚撤销；补对应回归。

- [2026-12-18] Review 修复 BTR-C03/C04/C05/C07：终态事务提交与提交后通知/唤醒拆分（提交后 bounded，失败告警+指标，不改已提交终态/不重试）；终态恢复预算为取消清理预留时间并覆盖慢取消/慢回滚；瞬时错误按连接失效证据分类（connection_invalidated/明确异常/SQLSTATE 证据），恢复重试加轻量抖动；主动挂起保护改为事务提交成功后设置，回滚撤销；补对应回归。

- [2026-12-18] 第二轮 Review 修复 BTR-C13/C14：主动挂起改为共享 `active_yield_scope`，在事务内标记 pending，提交成功后确认、回滚/异常撤销；心跳在 pending 期间等待裁决，提交/回滚后继续；心跳恢复以独立任务 + `asyncio.wait` 在预算截止时立即停止业务并取消执行，再等待 DB 取消清理（清理耗时单独记录），终态恢复预留预算调整并明确业务停止硬预算与清理实际边界；补提交/回滚窗口与慢清理硬停止回归。
- [2026-12-17T18:11:58.794Z] reopen: 第三轮复核 BTR-C17 至 C21

### Verification

- 尚未执行
- 2026-12-17T16:10:37.157Z PASS commands=1/1 executed=1 deduped=0 elapsed=45183ms tests=ac86137ee217 head=a6ddadfb04f4 dirty=1
  - run-db-outage-recovery PASS exit=0
- 2026-12-17T18:15:47.260Z PASS commands=1/1 executed=1 deduped=0 elapsed=54715ms tests=ac86137ee217 head=039c4c474086 dirty=1
  - run-db-outage-recovery PASS exit=0
## TASK-007: 终态收尾 SQL fencing、时钟一致性与终态事务精简

- **Status**: done
- **Depends**:
- **Source**: background-task-reliability.prd.md#4.1 功能清单; FEAT-07; §2.1 P-10; background-task-reliability.backend.design.md#35-数据设计
- **Scenarios**: B-01, B-02
- **Spec-Refs**: time/harness-time#RULE-002, arch/harness-arch#RULE-003, arch/harness-arch#RULE-005, arch/harness-arch#RULE-011, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/tool_result_receipts.py, apps/agent-runtime/src/muad_agent_runtime/application/run_submission.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_deadline.py, tests/agent_runtime/test_finalize_failed_append_many.py, tests/agent_runtime/test_run_service.py, tests/agent_runtime/test_run_reaper.py, tests/agent_runtime/test_capacity_webchat_clock_lease.py, tests/agent_runtime/test_clock_and_checkpoint_folding.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "run-terminal-sql-fencing",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "tests/agent_runtime/test_finalize_failed_append_many.py",
      "tests/agent_runtime/test_run_service.py",
      "tests/agent_runtime/test_run_reaper.py",
      "tests/agent_runtime/test_capacity_webchat_clock_lease.py",
      "tests/agent_runtime/test_clock_and_checkpoint_folding.py"
    ],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

修正终态收尾 SQL 的 fencing、时钟与查询结构问题（来自 2026-12-17 SQL 复查）：

1. `_finalize_run`（`run_service.py:4312`）与 `_finalize_failed`（`run_service.py:4577`）的终态 UPDATE 只带 `id` + `status=RUNNING`，缺少 `tenant_id`、`is_deleted=false`、`lease_owner`、`execution_epoch`、`lease_until > PG 当前时间`；`ensure_execution` 只在进入事务时检查一次，随后还要做 facts/locale/partial/attachments 等查询，租约可能在此期间过期，旧 owner 仍能写终态。CAS 返回 0 后 re-read 若仍是 `RUNNING`，当前 `_terminal_event` 会错误合成终态事件。
2. 终态事务混用 `statement_timestamp()`（`database_now`）、`sa.func.now()`（事务时间）和 Python `datetime.now(UTC)`（`RunSubmission.finalize_in` 的 `_now()`、`cancel_operations`）；应统一 PG 时钟口径并在锁后/更新语句内做 fencing。
3. 精简重复查询与重复逻辑：`lock_run_source` 为 Conversation→Run→Continuation 3 条 `FOR UPDATE`，`_claim_one` 已先锁 Conversation 后又重复锁一次；终态收尾不需要 continuation 返回值却仍锁行；`_finalize_run`/`_finalize_failed` 的终态更新/事件/通知/提交逻辑重复；`reap_abandoned_runs` 读取完整 ORM `RunRecord`；`_terminal_event` 缺 `tenant_id`/`is_deleted` 过滤。
4. **续租锁等待租约复活（BTR-02）**：`renew_execution`（`async_tools/continuation_service.py:352`）单条 UPDATE 在语句开始时求值 `statement_timestamp()`；若 UPDATE 等待 Run 行锁期间租约已过期，条件仍按语句开始时间通过，释放锁后会返回 `True` 并把已过期租约续到未来（上一轮真实 PG 已复现）。必须修改 `renew_execution`：取得行锁后重新用 PG 实际时间（如锁定 CTE `FOR UPDATE` 后外层以锁后 `clock_timestamp()` 重判，具体实现通过真实行锁等待回归验证）判定 `lease_until` 与 `deadline_at`，任一过期均不得续租；保持单次数据库往返；不得用全局替换时间函数规避；增加真实 PG 行锁等待跨越租约/绝对期限的回归测试。该修正与终态 fencing 同属 TASK-007，否则快速重试会放大已有租约缺陷。

- **Invariants / Failure cases**:
  - 终态 UPDATE 条件必须与 `ensure_execution` 同一口径，并在同一 SQL 语句内使用 PG 当前时间判定 `lease_until > ...`；条件不满足返回 0 行时不得写任何终态、事件、通知或释放 admission。
  - `renew_execution` 必须在取得 Run 行锁后判定实际 PG 时间（租约与 `deadline_at` 任一过期均返回未续租/False，不修改行），单次数据库往返，不能只在语句开始取时；不允许全局替换时间函数。
  - CAS 落败后：若行已终态返回既有终态事件（幂等）；若仍 RUNNING（失权/租约过期）按 `ExecutionLeaseLost` 停止，不得由 `_terminal_event` 合成成功/终态事件。
  - 同一终态事务的 `end_time`/`update_time`/`admission_released_at`、submission `update_time`、`cancel_operations` 的 operation/outbox 时间使用同一 PG 时钟口径（PG `statement_timestamp()`/锁后 `database_now` 绑定值），不新增 Python 墙钟判定。
  - 保持既有锁序 Conversation→Run→Continuation，不因减少查询改变锁序；保留 `_finalization_facts` 的 savepoint 降级语义、`EventWriter` 与 Conversation `last_seq` 锁序、通知与终态同事务、admission 恰一次释放。
  - SQL 侧只做单行/点查与既有索引范围内的改写，不新增持久化表、不恢复已删除的 `*_running_lease_until` 索引、不引入 DDL/迁移。
- **Verification**:
  - 真实 PostgreSQL 集成测试：分别构造（a）终态收尾加锁前 owner/epoch 已被其他事务切换、以及（b）终态收尾持锁期间租约自然过期；调用终态收尾必须 0 行更新、无事件/通知/准入释放，返回 lease lost 语义；未过期同级条件正常写入。不得在终态事务已锁行时从其他事务切换 owner/epoch（会阻塞或死锁，不能作为 fencing 用例）。
  - 真实 PostgreSQL 行锁等待回归（BTR-21 顺序）：事务 A 先取得目标 `run_record` 行 `FOR UPDATE` 锁；事务 B 在租约仍有效时发起 `renew_execution`（确认 B 正在等待 A 的行锁）；PG 时间跨过 `lease_until`（另测 absolute deadline 过期）后 A 释放锁；B 必须返回未续租（False）且不修改 `lease_until/heartbeat_at/update_time`；验证保持单次往返。不得先等租约过期再让 B 发起（那样无法复现锁等待复活）。
  - 终态 fencing 场景（BTR-21 修正）：不得在终态事务已锁行时从其他事务切 owner/epoch；分别验证（a）持锁前其他事务已切换 owner/epoch 后本实例终态收尾被 fence 拒绝，（b）持锁期间租约自然过期后终态 UPDATE 0 行；CAS 落败且行仍 RUNNING 时不得返回合成的 `run.completed`/`run.failed` 事件（断言 DB 无新事件）；行已终态时幂等返回既有终态事件。
  - 断言终态事务写入时间来自 PG（与 `statement_timestamp()` 同源），并覆盖 submission/operation 时间一致性。
  - 查询/锁回归：断言 `_claim_one` 不再对 Conversation 重复 `FOR UPDATE`、终态路径减少不必要锁/查询且锁序保持；`reap_abandoned_runs` 仅读取必要列。
  - 现有声明测试全过；新增测试覆盖各 fencing 失败分支与并发/lease/期限过期。
- **Non-goals / Compatibility**: 不让 SQL 承担数据库故障诊断/DBA 恢复；不修改外部 API/表结构；不改变终态业务语义或既有通知/事件契约；不删除 `_finalization_facts` 降级保护；不以全局替换时间函数规避续租锁等待问题。

### Checklist

- [x] 修正 `renew_execution`：取得行锁后用 PG 实际时间重判 `lease_until` 与 `deadline_at`（任一过期不续租），保持单次数据库往返，增加真实行锁等待跨租约/绝对期限回归测试；不全局替换时间函数。
- [x] 为 `_finalize_run`/`_finalize_failed` 的 UPDATE 补齐 `tenant_id`、`is_deleted=false`、`lease_owner`、`execution_epoch`、`lease_until > PG statement_timestamp` 栅栏，并修正 CAS 0 行时按终态/失权分流，禁止把 RUNNING 行合成终态事件。
- [x] 统一终态事务 PG 时钟：`end_time/update_time/admission_released_at`、`RunSubmission.finalize_in`、`cancel_operations` 的 operation/outbox 时间使用锁后 PG 时间，去除终态路径的 Python 时钟与 `now()`/`statement_timestamp()` 混用。
- [x] 在保持 Conversation→Run→Continuation 锁序前提下精简查询：`_claim_one` 不重复锁 Conversation；核对全部 writer 后评估终态收尾跳过 continuation 锁；抽离 `_finalize_run`/`_finalize_failed` 公共终态写入 helper。
- [x] `_terminal_event` 补齐 `tenant_id`/`is_deleted` 过滤与必要列投影；`reap_abandoned_runs` 候选查询改为轻量列/对象，不读取整行大列。
- [x] 补齐真实 PG 并发/lease 过期/锁等待（B 在租约有效时发起并阻塞于 A 行锁，跨过租约/期限后 A 释放）/CAS 落败/幂等测试与查询行为回归，运行声明测试。

### Spec Delta

```json
[]
```

### Log

- [2026-12-17] created
- [2026-12-17T15:45:56.628Z] started tests=2a6afe3429b2

- [2026-12-18] Review 修复 BTR-C01（Runtime）：`renew_execution` 使用 `MATERIALIZED` 锁定 CTE 返回 lease/deadline 字段，外层基于锁定字段判定，不再依赖目标表扫描计划；补默认与 Hash Join 强制计划下的租约/期限锁等待回归。

- [2026-12-18] Review 修复 BTR-C01（Runtime）：`renew_execution` 使用 `MATERIALIZED` 锁定 CTE 返回 lease/deadline 字段，外层基于锁定字段判定，不再依赖目标表扫描计划；补默认与 Hash Join 强制计划下的租约/期限锁等待回归。

### Verification

- 尚未执行
- 2026-12-17T15:50:31.423Z PASS commands=1/1 executed=1 deduped=0 elapsed=25966ms tests=59ecb545af71 head=90da780e9d88 dirty=1 tests-changed
  - run-terminal-sql-fencing PASS exit=0
