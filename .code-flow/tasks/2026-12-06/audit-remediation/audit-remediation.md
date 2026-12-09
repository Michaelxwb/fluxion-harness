---
{"version":1,"requirement":"audit-remediation"}
---
# Tasks: 审计修复（2026-12-06，2026-12-09 补充）

> 设计：`audit-remediation.backend.design.md`。场景：`audit-remediation.scenarios.md`。  
> 当前代码基线：`9be595a8`。原设计基线 `aa8ed42f`。  
> 本任务文档只覆盖已确认范围；不修项见设计 §2.2。TASK-012 是条件项，当前**暂缓**。  
> TASK-004（WeCom SDK 日志脱敏）按用户决定不修，已移除；编号保留空缺，不重排。  
> 2026-12-08 复核：11 个 TASK 仍全部 `draft`；0 个完成，7 个部分具备基础，4 个未实现。逐项证据见设计 §13。

2026-12-09 新增 TASK-013 至 TASK-018，覆盖生产沙箱事故与三项吞吐改造。现场证据和验收口径见设计 §16。沙箱并发闸门、Redis 候选队列、工作区增量计量及单沙箱硬内存限额暂缓。

## 依赖批次

- **第一批（可并行）**：TASK-001、002、003、005、007、008、009、010。
- **第二批**：TASK-006（依赖 TASK-005，同一 `materialization.py`）、TASK-011（依赖 TASK-001/003，同一 Skill 包/工具面）。
- **条件项**：TASK-012 暂缓，不进入本轮发布；暴露 `/channels` 前实施。
- **沙箱修复**：TASK-013 → TASK-014 → TASK-015。TASK-015 采用默认 4096 + `SANDBOX_MAX_PROCESSES` 配置，保留 `RLIMIT_NPROC`；Pod PID 限额作为后续可选硬化，不作为本轮发布前置。
- **Worker 吞吐**：TASK-016 和 TASK-017 可独立实施。TASK-018 依赖 TASK-001 的文件路径安全边界。TASK-014/018 涉及同一个 Worker 执行器，合入时协调。TASK-018 先发布 Runtime，再发布 Worker。
- **混部容量验证**：TASK-016/017/018 共用 B-01 记录改造前后的吞吐、聊天延迟和旧服务表现。

## TASK-001: Skill 输出与草稿路径安全

- **Status**: done
- **Depends**:
- **Source**: audit-remediation.backend.design.md#4.1-skill-输出目录-symlink-逃逸、#4.2-skill-草稿目录-symlink-写入
- **Scenarios**: S-01, S-02
- **Spec-Refs**: artifact/harness-skill, secret/harness-secret
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/path_safety.py, packages/api-kit/src/muad_api/error_codes.py, config/api-messages.yaml, packages/agent-core/src/muad_agent_core/skill/contracts.py, packages/agent-core/src/muad_agent_core/skill/sandboxed.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/skill_draft_store.py, tests/agent_core/test_sandboxed_skill_executor.py, tests/agent_core/test_skill_output_path.py, tests/console_platform/test_skill_draft_diagnostics.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "skill-path-security",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_core/test_sandboxed_skill_executor.py", "tests/agent_core/test_skill_output_path.py", "tests/console_platform/test_skill_draft_diagnostics.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

Output：`collect_outputs` 增加必填 `workspace_root`，从受信 workspace 根到 `outputs/<execution_id>` 逐级 `lstat`，拒绝任何 symlink；通过后 `os.walk(followlinks=False)`，不再逐文件 `resolve`。Worker/Runtime 登记直接使用 `output.path`，不重新 resolve 根；失败记 `SKILL_OUTPUT_PATH_INVALID`、warning 和 `skill_output_path_invalid_total`，不登记 artifact。

Draft：`SkillDraftStore` 使用 `muad_skill_sdk.path_safety` 的统一根链校验和 `O_NOFOLLOW`/`dir_fd` 安全打开；`ensure/read/write/delete/export/restore/existing_size/_entries` 全部覆盖；`base.resolve()` 不再作为安全判断。失败复用 `DRAFT_PATH_INVALID` + `skill_draft_path_invalid_total`。

不保留旧 `collect_outputs(output_dir, limits)` 签名；调用方和测试一起改。

### Checklist

- [x] symlink 输出根被拒绝，canary 文件不登记为 artifact。
- [x] 子目录/子项 symlink 仍被跳过，正常输出不回归。
- [x] `<key>`、`skill-drafts/`、`agent/` 祖先 symlink 写入返回 `DRAFT_PATH_INVALID`，目标文件不变。
- [x] 正常草稿读写、导出 zip、restore 不回归。
- [x] 新增 `tests/agent_core/test_skill_output_path.py`，覆盖根 symlink、子项 symlink、正常路径。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "artifact/harness-skill",
    "rule": "Skill 输出与草稿路径必须从受信 workspace 根逐级校验，拒绝任何 symlink 组件；输出登记复用已校验路径，不重新解析根；草稿读写/导出必须使用不跟随 symlink 的安全打开。",
    "evidence": "TASK-001 修复输出根 symlink 逃逸和草稿祖先 symlink 写入；正常路径复用已校验根。"
  }
]
```

### Log

- [2026-12-06] created
- [2026-12-08] revalidated against 9be595a8：output 侧未实现，draft 仅叶级检查；补充 path_safety 与缺失测试文件
- [2026-12-08T19:38:15.719Z] started tests=8a88dbe4ad5e

### Verification

- 尚未执行
- 2026-12-08T19:52:16.892Z PASS commands=1/1 executed=1 deduped=0 elapsed=4671ms tests=8a88dbe4ad5e head=04ffcb6b45e0 dirty=1
  - skill-path-security PASS exit=0
## TASK-002: Internal Channel 服务身份与 token 比较

- **Status**: done
- **Depends**:
- **Source**: audit-remediation.backend.design.md#4.3-internal-channel-三个端点缺少服务身份、#4.6-内部服务-token-非常量时间比较
- **Scenarios**: S-03
- **Spec-Refs**: api/harness-api, auth/harness-auth
- **Paths**: apps/console-platform/backend/src/muad_console_platform/api/internal_channel.py, apps/console-platform/backend/src/muad_console_platform/application/runtime_credentials.py, apps/im-gateway/src/muad_im_gateway/application/console_client.py, tests/console_channel/conftest.py, tests/console_channel/test_channel_resolve_api.py, tests/console_channel/test_channel_bind_api.py, tests/console_channel/test_channel_skills_api.py, tests/console_internal/test_runtime_credentials.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "internal-service-auth",
    "argv": ["uv", "run", "pytest", "-q", "tests/console_channel/test_channel_resolve_api.py", "tests/console_channel/test_channel_bind_api.py", "tests/console_channel/test_channel_skills_api.py", "tests/console_internal/test_runtime_credentials.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

`internal_channel.py` 的 `APIRouter` 挂路由器级 `dependencies=[Depends(require_internal_service)]`，删除该文件内逐端点的 `internal_service` 参数；`resolve`、`bind`、`skills` 以及同文件其他端点统一受门控。`require_service_identity` 改为 `hmac.compare_digest`，空 token/空 expected 先拒绝。

Gateway 已发送 `X-Internal-Service`，不改协议。测试删除 `tests/console_channel/conftest.py` 的全局 header 注入，所有请求显式带 header；补三个端点的无 header/错 token/正确 token 用例。

这是当前 Spec 违规：`api/harness-api` 要求每个 `/internal/*` 业务路由都有服务身份门控，不能有例外。

### Checklist

- [x] `resolve`、`bind`、`skills` 不带 `X-Internal-Service` 返回 403。
- [x] 错误 token 返回 403，正确 token 保持现有行为。
- [x] `require_service_identity` 使用常量时间比较，空 token/空 expected 拒绝。
- [x] 测试显式传 header，不依赖 conftest 全局注入；`targets`/`bots`/bind 幂等测试同步改。
- [x] `auth/harness-auth` 受控端点清单加入 `/internal/channel/*`，由 Spec Delta 落为规则。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "auth/harness-auth",
    "rule": "Console 的 `/internal/channel/*` 与其他 `/internal/*` 业务路由一样必须挂服务身份门控；`require_service_identity` 必须使用常量时间比较，缺失/空 token 与空 expected 一律拒绝。",
    "evidence": "TASK-002 修复三个内部 Channel 端点无服务身份、token 非常量时间比较；Gateway 已带 header。"
  }
]
```

### Log

- [2026-12-06] created
- [2026-12-08] revalidated：三个端点仍无门控，`require_service_identity` 仍是非常量时间；确认这是 `api/harness-api` 现有规则的违规
- [2026-12-08T19:56:07.331Z] started tests=b7ad22fa5f58

### Verification

- 尚未执行
- 2026-12-08T19:56:33.363Z PASS commands=1/1 executed=1 deduped=0 elapsed=21972ms tests=b7ad22fa5f58 head=af0380130a35 dirty=1
  - internal-service-auth PASS exit=0
## TASK-003: 空 platforms 默认关闭平台会话

- **Status**: done
- **Depends**:
- **Source**: audit-remediation.backend.design.md#4.4-空-platforms-获得全部平台会话
- **Scenarios**: S-04
- **Spec-Refs**: platform/harness-project-platform, artifact/harness-skill
- **Paths**: packages/platform-sdk/src/muad_platform_sdk/skill_access.py, packages/platform-sdk/src/muad_platform_sdk/skill_bridge.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_shell.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, tests/platform_sdk/test_skill_bridge.py, tests/platform_sdk/test_unified_session_contract.py, tests/agent_runtime/test_skill_tools.py, tests/agent_runtime/test_draft_shell_platform_identity.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "platform-scope",
    "argv": ["uv", "run", "pytest", "-q", "tests/platform_sdk/test_skill_bridge.py", "tests/platform_sdk/test_unified_session_contract.py", "tests/agent_runtime/test_skill_tools.py", "tests/agent_runtime/test_draft_shell_platform_identity.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

删除平台会话的 AUTO/legacy 全量发现：

- `PlatformScope` 只保留 `SELECTED`/`NONE`；
- `SkillPlatformContext.__post_init__` 只按 `platform_keys` 归一为 `SELECTED if keys else NONE`，不看传入 scope；这样 `dataclasses.replace(..., platform_keys=declared)` 会自然提升为 SELECTED，不会把声明平台的 Skill 压成 NONE；
- `resolve()`/`allowed_keys()` 在 `NONE` 下统一 `PLATFORM_ACCESS_UNAVAILABLE`，删除 `_discover_keys()`；
- `skill_bridge._write_state` 不用 `legacy` 做授权分支，`legacy` 只影响响应形状；
- `list_platforms()` 在 SELECTED 下过滤到声明 keys，NONE 返回空/拒绝。

空 `platforms` 只关闭平台会话，不影响 `execute`/`workspace`/脚本/MCP。发布前只审计“使用 `session-manager` 且未声明 platforms”的生产 Skill；仓库当前未声明 platforms 的 Skill 没有运行期平台调用。

### Checklist

- [x] 空 `platforms` 的 Skill 仍能执行 workspace/execute。
- [x] 空 `platforms` 调 `session-manager get-state` 返回 `PLATFORM_ACCESS_UNAVAILABLE`。
- [x] 声明了平台的 Skill 只拿到声明范围；`list-platforms` 不泄露未声明平台。
- [x] `execute(target=workspace, platforms=[...])` 显式选择仍可用。
- [x] 更新 `test_unified_session_contract.py` 的 AUTO 断言，补空平台执行/拒绝用例。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "platform/harness-project-platform",
    "rule": "Skill 的平台会话范围只由 manifest 声明的 platforms 决定：空声明不获得任何平台会话，调用 session-manager 返回 PLATFORM_ACCESS_UNAVAILABLE；不得通过 legacy/发现接口扩大到未声明平台；list-platforms 只返回声明范围。",
    "evidence": "TASK-003 关闭空 platforms 获得全部平台会话；legacy CLI 只影响响应形状。"
  }
]
```

### Log

- [2026-12-06] created
- [2026-12-08] revalidated：`NONE` 原语存在但空 keys 仍 AUTO；确认 `replace()` 会重跑 `__post_init__`，不能只改一行默认值
- [2026-12-08T19:59:43.783Z] started tests=6dc6b7dba3fc

### Verification

- 尚未执行
- 2026-12-08T20:00:04.963Z PASS commands=1/1 executed=1 deduped=0 elapsed=21040ms tests=6dc6b7dba3fc head=4d400eddee26 dirty=1
  - platform-scope PASS exit=0
## TASK-005: Run 取消/park 与 DB 时钟

- **Status**: done
- **Depends**:
- **Source**: audit-remediation.backend.design.md#5.1-取消与-park-竞争、#5.10-租约迟到判定使用宿主时钟
- **Scenarios**: S-06
- **Spec-Refs**: snapshot/harness-snapshot, time/harness-time
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_cancellation.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_proposals.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/materialization.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py, apps/agent-runtime/src/muad_agent_runtime/application/tool_result_receipts.py, tests/agent_runtime/test_cancellation.py, tests/agent_runtime/test_stream_cancel_midway.py, tests/agent_runtime/test_tool_wait_state_machine.py, tests/agent_runtime/test_capacity_webchat_clock_lease.py, tests/agent_runtime/test_memory_redesign_confirmation.py, tests/agent_runtime/test_late_background_result.py, tests/agent_runtime/test_tool_result_materialization.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "run-cancel-and-clock",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_runtime/test_cancellation.py", "tests/agent_runtime/test_stream_cancel_midway.py", "tests/agent_runtime/test_tool_wait_state_machine.py", "tests/agent_runtime/test_capacity_webchat_clock_lease.py", "tests/agent_runtime/test_memory_redesign_confirmation.py", "tests/agent_runtime/test_late_background_result.py", "tests/agent_runtime/test_tool_result_materialization.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

取消：抽出模块级 `finalize_cancelled_run(session, run, now, reason)`，复用现有取消终态/准入释放/事件/关闭 interrupt 的写入。`try_wait` 行锁后检查 `cancel_requested`，为真则同事务收尾并返回 `FINISH`；`locked_confirmation_execution` 同样检查，返回 `cancelled` 信号，Human Question / memory confirmation 不再写 `WAITING_INPUT`。不扩展 `WaitDecision`，不新增事件类型。

DB 时钟：`materialization._read_batch/_commit` 每个事务取一次 `database_now`，传给 `ensure_execution`/`lock_execution`；`tool_result_receipts.receive_result` 取一次传给 `_is_late`；`operations.py` 的 deadline 判断改用 `database_now`；`locked_confirmation_execution` 复用同一个 now。

### Checklist

- [x] 取消与 park 竞争时 Run 终态为 `CANCELLED`，不进入 `WAITING_TOOL`/`WAITING_INPUT`，会话可立即接收新消息。
- [x] Human Question / memory confirmation suspend 同样处理。
- [x] 迟到/materialization/operations 使用 PG 时钟；宿主时钟偏差测试通过。
- [x] 现有取消、流取消、等待状态机测试不回归。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "time/harness-time",
    "rule": "Run/Task 的租约、迟到、排队期限判断统一使用 PostgreSQL now()/statement_timestamp；取消检查在同一行锁事务内完成；宿主时钟只用于计时、退避和展示。",
    "evidence": "TASK-005 修复 materialization/receipt/operations 的宿主时钟判定；每事务/批次取一次 PG 时钟。"
  }
]
```

### Log

- [2026-12-06] created
- [2026-12-08] revalidated：`try_wait`/`locked_confirmation_execution` 仍不检查取消；PG 时钟已在部分路径落地，materialization/receipts/operations 仍用宿主时钟
- [2026-12-08T20:09:28.727Z] started tests=daeb4002f2df

### Verification

- 尚未执行
- 2026-12-08T20:10:50.586Z PASS commands=1/1 executed=1 deduped=0 elapsed=81731ms tests=daeb4002f2df head=2404cb02ddc5 dirty=1
  - run-cancel-and-clock PASS exit=0
## TASK-006: 迟到结果物化泄漏与锁序

- **Status**: done
- **Depends**: TASK-005
- **Source**: audit-remediation.backend.design.md#5.3-迟到结果物化泄漏文件、#5.9-late-materialization-与-event-batcher-锁序相反
- **Scenarios**: S-07
- **Spec-Refs**: snapshot/harness-snapshot, worker/harness-worker
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/async_tools/materialization.py, apps/agent-runtime/src/muad_agent_runtime/application/event_batcher.py, apps/agent-runtime/src/muad_agent_runtime/application/tool_result_receipts.py, tests/agent_runtime/test_late_background_result.py, tests/agent_runtime/test_tool_result_materialization.py, tests/agent_runtime/test_late_materialization_concurrency.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "late-materialization",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_runtime/test_late_background_result.py", "tests/agent_runtime/test_tool_result_materialization.py", "tests/agent_runtime/test_late_materialization_concurrency.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

`_commit_late` 改用 `lock_run_source`（Conversation → Run），返回已提交的 inbox id 集合；run 缺失/会话删除返回空集合。`materialize_late_results` 对未提交部分丢弃 `prepared`，正常提交保留；0 提交、部分提交、异常都记 warning + `background_result_late_discarded_total`。

`_late_batch` 仍不 `SKIP LOCKED`；两个副本可以并发准备，靠提交集合和丢弃收口。

### Checklist

- [x] 输家不留下没有 artifact 行的临时文件；部分提交只丢未提交部分。
- [x] soft-deleted conversation 且 payload 超过外置阈值时不留下文件。
- [x] 非 late 物化和正常 late 物化不回归。
- [x] 并发终态事件与 late result 不死锁，批内其他 Run 不失败。
- [x] 新增 `tests/agent_runtime/test_late_materialization_concurrency.py`。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "snapshot/harness-snapshot",
    "rule": "迟到结果物化失败或未提交必须丢弃临时产物并显式计量；物化锁序与 event batcher 一致（Conversation → Run）。",
    "evidence": "TASK-006 修复 0 提交泄漏和 Run→Conversation 反向锁序。"
  }
]
```

### Log

- [2026-12-06] created
- [2026-12-08] revalidated：异常路径已有丢弃；0 提交泄漏和锁序仍存在；并发测试文件不存在
- [2026-12-08T20:13:48.620Z] started tests=de950151eed9

### Verification

- 尚未执行
- 2026-12-08T20:13:57.642Z PASS commands=1/1 executed=1 deduped=0 elapsed=8900ms tests=de950151eed9 head=4fd5a2451b54 dirty=1
  - late-materialization PASS exit=0
## TASK-007: 投递 outbox、监督器与耗尽状态

- **Status**: done
- **Depends**:
- **Source**: audit-remediation.backend.design.md#5.2-平台设置故障耗尽-outbox-重试、#5.8-投递监督器中途取消批次、#5.11-达到重试上限的投递永久-pending
- **Scenarios**: S-08
- **Spec-Refs**: worker/harness-worker, im/harness-im
- **Paths**: apps/agent-worker/src/muad_agent_worker/delivery/message_outbox.py, apps/agent-worker/src/muad_agent_worker/delivery/service.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_pump.py, tests/agent_worker/test_task_message_outbox.py, tests/agent_worker/test_delivery.py, tests/agent_worker/test_delivery_messages.py, tests/agent_runtime/test_message_delivery.py, tests/agent_runtime/test_capacity_webchat_delivery_pump.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-reliability",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_worker/test_task_message_outbox.py", "tests/agent_worker/test_delivery.py", "tests/agent_worker/test_delivery_messages.py", "tests/agent_runtime/test_message_delivery.py", "tests/agent_runtime/test_capacity_webchat_delivery_pump.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

Outbox：`_ClaimedOutbox` 记录 `attempts_before`；设置不可用时 CAS 恢复 attempts 并清 lease；真实发送失败仍消耗 attempts。新增 `message_outbox_settings_failures` 和进程内连续失败 warning；不新增列。

监督器：`DeliveryLoop` 和 `TaskMessageOutboxLoop` 每完成一条就 `record_loop_tick`，整批结束的 tick 保留；`network_stale_sec` 保持单次调用预算。

耗尽：`TaskDelivery._settle_stranded` 对无 lease 的耗尽 PENDING 结算 `DELIVERY_ATTEMPTS_EXHAUSTED`，有 lease 的过期仍 `DELIVERY_ATTEMPT_ABANDONED`；Runtime `MessageDeliveryPump.claim_due` 在选候选前结算耗尽 PENDING，记 `message_delivery_attempts_exhausted_total`。

### Checklist

- [x] 设置故障 10 次后 attempts 不增长；恢复后成功投递。
- [x] 20 条慢投递不被监督器中途取消，不重复发送。
- [x] 无 lease 的耗尽 PENDING 变 FAILED；有 lease 的崩溃预留仍按原逻辑结算。
- [x] 更新 `test_b266_attempt_budget_bounds_the_claim_set` 的旧“耗尽仍 PENDING”断言。
- [x] 真实发送失败仍按预算消耗 attempts。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "worker/harness-worker",
    "rule": "投递 attempts 只由真实发送失败消耗；平台设置不可用不消耗并单独计量；耗尽的 PENDING 必须结算为 FAILED；投递循环按单条推进心跳，监督器不得把慢批次当停摆。",
    "evidence": "TASK-007 修复设置故障耗尽、监督器误杀和耗尽 PENDING 永久悬挂。"
  }
]
```

### Log

- [2026-12-06] created
- [2026-12-08] revalidated：设置失败仍消耗 attempts；整批结束才心跳；无 lease 耗尽仍悬挂；现有 runtime pump 测试断言旧行为
- [2026-12-08T20:20:30.857Z] started tests=d56b82ad1d48

### Verification

- 尚未执行
- 2026-12-08T20:21:12.089Z PASS commands=1/1 executed=1 deduped=0 elapsed=41101ms tests=d56b82ad1d48 head=72accee436c2 dirty=1
  - delivery-reliability PASS exit=0
## TASK-008: 调度 DST 与到期积压

- **Status**: done
- **Depends**:
- **Source**: audit-remediation.backend.design.md#5.6-dst-gap-跳过下一个真实触发点、#5.7-到期积压被误判-misfire
- **Scenarios**: S-09
- **Spec-Refs**: worker/harness-worker, time/harness-time
- **Paths**: apps/agent-worker/src/muad_agent_worker/scheduler/recurrence.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, tests/agent_worker/test_scheduled_v2_recurrence.py, tests/agent_worker/test_scheduler_misfire.py, tests/agent_worker/test_scheduler.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "scheduler-dst-and-backlog",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_worker/test_scheduled_v2_recurrence.py", "tests/agent_worker/test_scheduler_misfire.py", "tests/agent_worker/test_scheduler.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

DST：`_next_fireable`/`_walk`/`plan_occurrence` 的 following-slot 循环改用本地壁钟游标；GAP 时 `cursor_local = slot.local` 继续，NORMAL/FOLD 返回 `slot.utc`；`occurrence_count`/`max_occurrences`/`slots_consumed` 用同一循环。

积压：`run_fire_forever` 取一次 `moment` 和一个 `settings_cache`，循环调用 `run_due(now=moment, settings_cache=...)`；返回非 0 时不 sleep，用同一 moment 继续下一批，返回 0 后再 sleep。`run_due` 保持每批最多 `scheduler_batch_size` 条，不做长时间占用；`settings_cache` 只活一个 drain cycle，按 tenant 缓存。不新增配置/时间预算。

### Checklist

- [x] 纽约 2026-03-08 每小时 cron 在 03:00 触发（01:00 → 03:00 → 04:00）。
- [x] `0 2,3 * * *` 的 03:00 触发。
- [x] 1,000 条 09:00 due 全部产生 Fire，没有 MISFIRE；settings 调用次数 = tenant 数。
- [x] `occurrence_count` 和 `max_occurrences` 在 gap 场景不偏移。
- [x] 单条失败不影响同轮其他 Schedule。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created
- [2026-12-08] revalidated：DST 仍 UTC 游标；`run_due` 仍 100 条/轮 + 10s poll，1,000 条尾部必 MISFIRE；每条 due 重新取 settings
- [2026-12-08T20:25:49.944Z] started tests=714a645c785b

### Verification

- 尚未执行
- 2026-12-08T20:26:34.606Z PASS commands=1/1 executed=1 deduped=0 elapsed=44532ms tests=714a645c785b head=ae5630374321 dirty=1
  - scheduler-dst-and-backlog PASS exit=0
## TASK-009: 嵌套 Batch 与混合消息

- **Status**: done
- **Depends**:
- **Source**: audit-remediation.backend.design.md#5.4-嵌套-batch-父任务不结算、#5.5-混合消息文字丢失
- **Scenarios**: S-10
- **Spec-Refs**: worker/harness-worker, im/harness-im
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/batch_fanin.py, packages/im-core/src/muad_im_core/inbound_batch.py, tests/agent_worker/test_batch_fanin.py, tests/im_core/test_inbound_batch.py, tests/gateway/test_inbound_batch_failure.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "batch-and-mixed-message",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_worker/test_batch_fanin.py", "tests/im_core/test_inbound_batch.py", "tests/gateway/test_inbound_batch_failure.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

嵌套 BATCH：`_cas_parent` 在 `write_terminal` 成功后调用 `settle_child(session, parent, moment)`，递归向上聚合到根或非 BATCH；保留父任务已终态的短路。

混合消息：`_merge` 按插入顺序拼接所有非空 `frame.text`，用换行分隔；`primary` 继续只负责 route/metadata，attachments 保持全量。保持现有“第二条文字触发 flush”。

### Checklist

- [x] 嵌套 BATCH 外层父任务最终 COMPLETED，不停在 `WAITING_EXTERNAL`。
- [x] 先文字、后“文字+图片”的合并事件包含两段文字，媒体引用完整。
- [x] 单层 batch、纯文字、纯媒体不回归。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "worker/harness-worker",
    "ref": "RULE-005",
    "before": "fan-in 只对 BATCH 父执行生效；请求取消的父任务必须由取消路径收尾为 `CANCELLED`，不得被扇入改写成成功或失败；Agentic ASYNC Skill 子 Task 不是 BATCH 子任务，父 Execution 必须继续等待 operation 结果。",
    "rule": "fan-in 只对 BATCH 父执行生效；BATCH 父执行写终态后必须继续调用 `settle_child` 向上聚合，直到根或非 BATCH；请求取消的父任务必须由取消路径收尾为 `CANCELLED`，不得被扇入改写成成功或失败；Agentic ASYNC Skill 子 Task 不是 BATCH 子任务，父 Execution 必须继续等待 operation 结果。",
    "evidence": "TASK-009 修复嵌套 BATCH 父任务不向上结算；单层 fan-in 语义不变。"
  }
]
```

### Log

- [2026-12-06] created
- [2026-12-08] revalidated：`_cas_parent` 仍不调用 `settle_child`；`_merge` 仍只取 primary text
- [2026-12-08T20:28:07.131Z] started tests=508cb98cf4e6

### Verification

- 尚未执行
- 2026-12-08T20:33:07.368Z FAIL commands=0/1 executed=1 deduped=0 elapsed=300106ms tests=508cb98cf4e6 head=984d1a7e4ffc dirty=1
  - batch-and-mixed-message TIMEOUT exit=143
- 2026-12-08T20:45:31.076Z PASS commands=1/1 executed=1 deduped=0 elapsed=9492ms tests=508cb98cf4e6 head=984d1a7e4ffc dirty=1
  - batch-and-mixed-message PASS exit=0
## TASK-010: 长 Run 的 WeCom 回复目标

- **Status**: done
- **Depends**:
- **Source**: audit-remediation.backend.design.md#5.12-长-run-丢失-wecom-回复目标
- **Scenarios**: S-11
- **Spec-Refs**: im/harness-im
- **Paths**: apps/im-connector/src/muad_im_connector/platform_settings.py, apps/im-connector/src/muad_im_connector/runtime.py, apps/im-connector/src/muad_im_connector/reply_store.py, apps/im-connector/src/muad_im_connector/outbound.py, tests/im_connector/test_platform_settings_client.py, tests/im_connector/test_outbound_frame_pacing.py, tests/im_connector/test_reply_store_ttl.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "wecom-reply-target-ttl",
    "argv": ["uv", "run", "pytest", "-q", "tests/im_connector/test_platform_settings_client.py", "tests/im_connector/test_outbound_frame_pacing.py", "tests/im_connector/test_reply_store_ttl.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

`ConnectorPlatformSettings` 在现有按租户缓存里增加 `reply_target_ttl_sec = max(agent.deadline_ms / 1000, task.execution_timeout_sec, task.default_deadline_hours * 3600) + 余量`；`ConnectorRuntime` 在入站 `remember_message`/`remember_route` 时传入该 TTL。不新增系统配置项，`ReplyStore` 用每个目标自己的 `ttl_sec` 初始化/刷新 message/run/stream/ref；旧目标没有 `ttl_sec` 时用安全默认。平台设置不可用时用契约默认值计算并 warning。

message target 丢失时 `_usable_reply` 返回 `REPLY_REF_EXPIRED`；`_terminal` 走 `send_active` 前用已知 `message_id` 调 `mark_finished`，避免迟到 delta 重开气泡。不改变 WebChat 语义。

### Checklist

- [x] 6 分钟 Run 的最终答案复用原 stream。
- [x] 原 stream 被 finish，没有悬挂气泡。
- [x] message target 丢失时 `REPLY_REF_EXPIRED`、兜底和指标可见。
- [x] TTL 来自现有 `agent.deadline_ms` / `task.execution_timeout_sec` / `task.default_deadline_hours`，不新增系统配置项。
- [x] TTL 刷新可通过 Redis TTL 断言；`test_reply_store_ttl.py` 新增。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "im/harness-im",
    "rule": "WeCom 回复目标的保留期必须覆盖 Run/Task 最大期限并在每次 delta/terminal 使用时刷新；目标丢失时显式记 REPLY_REF_EXPIRED、尽量收尾原 stream，再走 send_active 兜底。",
    "evidence": "TASK-010 修复 5 分钟 TTL 导致长 Run 丢原 stream；不改变 WebChat 语义。"
  }
]
```

### Log

- [2026-12-06] created
- [2026-12-08] revalidated：message/stream TTL 仍 300s，不刷新；message target 过期无 `REPLY_REF_EXPIRED`；测试文件不存在
- [2026-12-08] 调整：不新增 `connector_reply_target_ttl_sec`，复用现有 `agent.deadline_ms` / `task.execution_timeout_sec` / `task.default_deadline_hours`
- [2026-12-08T20:51:04.173Z] started tests=9b38b7e14da8

### Verification

- 尚未执行
- 2026-12-08T20:51:15.962Z PASS commands=1/1 executed=1 deduped=0 elapsed=11661ms tests=9b38b7e14da8 head=4c45767c63d7 dirty=1
  - wecom-reply-target-ttl PASS exit=0
## TASK-011: Skill 上下文索引、分页与搜索

- **Status**: done
- **Depends**: TASK-001, TASK-003
- **Source**: audit-remediation.backend.design.md#6-c-批skill-上下文编号-20
- **Scenarios**: S-11
- **Spec-Refs**: artifact/harness-skill
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/skill_package.py, packages/skill-sdk/src/muad_skill_sdk/skill_resources.py, packages/api-kit/src/muad_api/error_codes.py, config/api-messages.yaml, packages/agent-core/src/muad_agent_core/skill/, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/skill_validator.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_agentic_skill_argv.py, tests/console_skill/test_validator_boundaries.py, tests/agent_core/test_skill_context_window.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "skill-context",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_runtime/test_skill_tools.py", "tests/agent_worker/test_agentic_skill_argv.py", "tests/console_skill/test_validator_boundaries.py", "tests/agent_core/test_skill_context_window.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

共享常量放 `muad_skill_sdk`：`MAX_INSTRUCTION_BYTES`、`WARN_INSTRUCTION_BYTES`、`MAX_INLINE_SKILL_BYTES`、`MAX_RESOURCE_BYTES`、`RESOURCE_PAGE_LINES`；使用固定安全默认，不依赖生产统计，调用方可通过 `max_instruction_bytes` 覆盖。`SkillPackage.load` 读取 `cap+1`，超过返回前缀 + `instructions_truncated=true`，不 OOM。

`load_skill` 增加有界 `resources` 索引（path/size/kind/headings/preview；条目数和 preview 预算由 `muad_skill_sdk` 常量约束；二进制只列 path/size/kind；`resource_index_truncated`）。`read_skill_resource` 删除 `offset_bytes`，改 `offset_line`/`limit_lines`，返回 `next_offset_line`/`truncated`/`total_lines`（行数首次扫描后按 artifact+path 缓存）；新增 `search_skill_resource` 字面量搜索（`max_hits`/`context_lines`）。Runtime 和 Worker 共用 `muad_skill_sdk.skill_resources`，Worker 不再整份读 `SKILL.md`/资源。

Console `skill_validator`：先 `stat` 原始 `SKILL.md` 字节数；新导入超过 `MAX_INSTRUCTION_BYTES` 拒绝 `SKILL_INSTRUCTIONS_TOO_LARGE`，超过 64 KiB 只 warning。历史 artifact 返回前缀 + 标记，不阻断加载。

### Checklist

- [x] 10 MB reference 返回索引，搜索命中，分页读完整。
- [x] 小 Skill 的 `load_skill`/`read_skill_resource` 行为与现在一致（多 `resources` 字段）。
- [x] 超大 `SKILL.md` 新导入拒绝；历史不 OOM。
- [x] 二进制 asset 不被当文本读；索引有界，`resource_index_truncated` 可见。
- [x] Runtime 与 Worker 共用 `muad_skill_sdk` 的上限与 `read_skill_resource` 行分页；`search_skill_resource` 仅 Runtime 交互入口提供（Worker 不提供资源搜索）；新增 `tests/agent_core/test_skill_context_window.py`。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "artifact/harness-skill",
    "rule": "Skill 内容读取必须有界：SKILL.md 有硬上限与告警线；load_skill 返回有界资源索引；read_skill_resource 按行分页；search_skill_resource 只做字面量搜索；二进制资源不得按文本读取。",
    "evidence": "TASK-011 用索引/行分页/字面量搜索替代整包读取；Runtime 与 Worker 共用上限。"
  }
]
```

### Log

- [2026-12-06] created
- [2026-12-08] revalidated：Runtime 已有 32 KiB inline + 256 KiB 字节分页 + 二进制拒绝；但 `SkillPackage.load` 整份读，无索引/行分页/搜索/导入上限；Worker 无界；测试文件不存在
- [2026-12-08T20:58:15.392Z] started tests=073d36a8ff5e
- [2026-12-09] review 对齐：Worker 不提供 `search_skill_resource`；checklist 收窄为共享上限与 `read_skill_resource` 行分页，设计 §6.5/§6.8 同步。

### Verification

- 尚未执行
- 2026-12-08T20:58:25.541Z PASS commands=1/1 executed=1 deduped=0 elapsed=10016ms tests=073d36a8ff5e head=ddc9bc3ed834 dirty=1
  - skill-context PASS exit=0
## TASK-012: Webhook body 有界读取（已实现，基础 ingress 未暴露）

- **Status**: done
- **Depends**:
- **Source**: audit-remediation.backend.design.md#7-条件项webhook-body编号-15
- **Scenarios**: S-12
- **Spec-Refs**: im/harness-im, api/harness-api
- **Paths**: apps/im-gateway/src/muad_im_gateway/api/webhook.py, apps/im-gateway/src/muad_im_gateway/channels/webhook.py, deploy/k8s/base/ingress.yaml, tests/gateway/test_webhook_channel.py, tests/architecture/test_k8s_deploy_manifests.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**: 有界读取已实现；基础 ingress 不暴露 `/channels`，暂不进入发布路径

### Tests

```json
[
  {
    "id": "webhook-body-limit",
    "argv": ["uv", "run", "pytest", "-q", "tests/gateway/test_webhook_channel.py", "tests/architecture/test_k8s_deploy_manifests.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

`webhook` 路由已实现 Content-Length 预检 + `request.stream()` 上限；`/channels` 路由已挂载，基础 ingress 没有该路径，所以暂不进入发布路径。

安全阀：在 `tests/architecture/test_k8s_deploy_manifests.py` 断言基础 ingress 不含 `/channels`；任何部署放开前，必须先实现：先读 `Content-Length` 超限不读 body；无 Content-Length/chunked 用 `request.stream()` 达到上限立即中止并返回 413/校验错误；正常签名请求不变。

### Checklist

- [x] 基础 ingress 不含 `/channels` 的架构断言存在。
- [x] 暴露 `/channels` 前实现 Content-Length 预检 + chunked 上限。
- [x] 正常 payload 不回归；代码已实现有界读取，基础 ingress 未暴露，不进入发布路径。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created
- [2026-12-08] revalidated：仍先读完整 body；基础 ingress 未暴露 `/channels`；本轮标记 deferred，增加 ingress 安全阀测试
- [2026-12-09T03:10:37.677Z] started tests=e9f984fc9e0b
- [2026-12-09] review 对齐：代码已实现 Content-Length 预检 + stream 上限；标题/Skip-Reason 改为“已实现，ingress 未暴露”。

### Verification

- 尚未执行
- 2026-12-09T03:10:54.640Z PASS commands=1/1 executed=1 deduped=0 elapsed=16834ms tests=e9f984fc9e0b head=05a172dcf2e0 dirty=1
  - webhook-body-limit PASS exit=0
## TASK-013: 接通沙箱临时空间配置

- **Status**: done
- **Depends**:
- **Source**: audit-remediation.backend.design.md#162-pid-限额和-tmpfs
- **Scenarios**: S-13
- **Spec-Refs**: artifact/harness-skill, arch/harness-arch
- **Paths**: .env.example, docs/configuration-inventory.csv, packages/common/src/muad_common/settings.py, packages/agent-core/src/muad_agent_core/sandbox/spec.py, packages/agent-core/src/muad_agent_core/sandbox/factory.py, packages/agent-core/src/muad_agent_core/sandbox/bwrap.py, tests/agent_core/test_sandbox_runner.py, tests/agent_core/test_sandboxed_skill_executor.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-013-regression",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_core/test_sandbox_runner.py", "tests/agent_core/test_sandboxed_skill_executor.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

在共享 bwrap 装配读取 `SharedSettings.sandbox_tmpfs_bytes`，把生效值接到 `--size`。默认 16 MiB，同步更新环境变量示例和配置清单。Runtime、Worker、草稿和工作区入口使用同一配置来源。灰度部署核对现有变量覆盖，人工场景使用生产同版镜像验证代表性大文档。

### Checklist

- [x] 默认值和显式覆盖都反映到 bwrap `--size`。
- [x] Runtime、Worker、草稿和工作区的常规配置接线一致。
- [x] 临时目录配置覆盖保持合法值校验，原有挂载及输出目录契约通过回归。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "artifact/harness-skill",
    "rule": "各 Skill 沙箱入口使用部署侧 SharedSettings 提供的临时空间上限，编译实际命令时使用该生效值。",
    "evidence": "以正式 Skill 和其他沙箱入口的真实启动参数验证配置传递。"
  }
]
```

### Log

- [2026-12-09] created
- [2026-12-08T21:01:33.565Z] started tests=d58bca2b9f47

### Verification

- 尚未执行
- 2026-12-08T21:01:39.058Z PASS commands=1/1 executed=1 deduped=0 elapsed=5363ms tests=d58bca2b9f47 head=fa81a9069a5a dirty=1
  - task-013-regression PASS exit=0
## TASK-014: 沙箱启动事实与失败诊断

- **Status**: done
- **Depends**: TASK-013
- **Source**: audit-remediation.backend.design.md#163-启动事实重试与审计
- **Scenarios**: S-14
- **Spec-Refs**: artifact/harness-skill, arch/harness-arch, logging/harness-log, worker/harness-worker, api/harness-api
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/spec.py, packages/agent-core/src/muad_agent_core/sandbox/runner.py, packages/agent-core/src/muad_agent_core/sandbox/bwrap.py, packages/agent-core/src/muad_agent_core/skill/sandboxed.py, packages/api-kit/src/muad_api/error_codes.py, config/api-messages.yaml, tests/agent_core/test_sandbox_runner.py, tests/agent_core/test_sandboxed_skill_executor.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-014-regression",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_core/test_sandbox_runner.py", "tests/agent_core/test_sandboxed_skill_executor.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

保持 bwrap 原样，不构建基础镜像、不接 `--json-status-fd`、不加 entry wrapper。父进程 `create_subprocess_exec` 失败，以及 bwrap 在创建/派生命令前的 fork/clone/namespace 失败（按其 stderr 首行前缀识别），统一归一为 `SANDBOX_START_FAILED`（`execution_started=False`），按可安全重试处理；其他 `bwrap:` stderr 只记有界 warning `sandbox_start_unconfirmed`，不改变结果。识别依赖 bwrap 与子进程共用的 stderr 前缀，子进程理论上可伪造；产品接受该启发式（这类启动失败应重试），因此不引入 status FD。

生产同版镜像实测：正常执行有 `exit-code`；exec、超时、取消没有可区分的公开状态，保持 `execution_started=None`，沿用未知结果与重试保护。不新增启动失败指标、审计字段或 Pod/节点诊断列；关联 ID 由现有日志上下文提供。

### Checklist

- [x] 父进程 `create_subprocess_exec` 失败返回 `SANDBOX_START_FAILED` / `spawn` / `started=False`。
- [x] bwrap 自身失败（`bwrap:` stderr）有 `sandbox_start_unconfirmed` warning，包含退出码和限长首行；匹配启动前缀的失败归一为 `started=False`。
- [x] bwrap fork/clone/namespace 前缀按启动失败重试；exec、超时、取消保持未知，不改变现有重试处置。
- [x] 脚本普通非零退出、成功执行和伪造 `bwrap:` 文本：伪造会命中同一前缀启发式；接受该风险并保留重试。
- [x] 不新增镜像构建、状态 FD、wrapper、指标或审计字段。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "artifact/harness-skill",
    "rule": "只有识别到沙箱进程未启动（父进程 spawn 失败，或 bwrap 在创建/派生命令前的 fork/clone/namespace 失败；bwrap 按 stderr 前缀识别，子进程可伪造，产品接受该风险）才可以记 execution_started=False；bwrap 的其他退出、stderr 和退出码不能单独证明脚本未执行。其余启动失败保持未知并沿用既有副作用和重试约束。",
    "evidence": "bwrap fork/clone/namespace 前缀回归；父进程 spawn 失败回归。"
  },
  {
    "id": "DELTA-002",
    "op": "add",
    "target": "logging/harness-log",
    "rule": "bwrap 自身启动失败记录带关联身份的限长 warning；匹配已知启动前缀的失败同时置 execution_started=False 并按启动失败重试，其他 bwrap stderr 仅作诊断。",
    "evidence": "bwrap fork/clone 前缀回归；伪造风险接受；其他 bwrap 文本不改变事实。"
  }
]
```

### Log

- [2026-12-09] created
- [2026-12-09] verified bwrap 0.13.1: normal writes exit-code; clone/fork/exec/timeout/cancel have no distinguishable public status
- [2026-12-09] decision: 不构建镜像、不接状态 FD、不加 wrapper；仅 spawn 结构化 + bwrap: warning；其余保持 unknown
- [2026-12-09T02:06:12.767Z] started tests=76324a08673e
- [2026-12-09] review 对齐：bwrap 启动前缀按启动失败重试；接受子进程伪造风险；artifact/logging Spec Delta 与代码一致。

### Verification

- 尚未执行
- 2026-12-09T02:06:18.280Z PASS commands=1/1 executed=1 deduped=0 elapsed=5352ms tests=76324a08673e head=97f11438a78d dirty=1
  - task-014-regression PASS exit=0
## TASK-015: 沙箱进程上限默认 4096 与配置化

- **Status**: done
- **Depends**: TASK-014
- **Source**: audit-remediation.backend.design.md#162-pid-限额和-tmpfs
- **Scenarios**: S-15
- **Spec-Refs**: arch/harness-arch, artifact/harness-skill
- **Paths**: .env.example, docs/configuration-inventory.csv, packages/common/src/muad_common/settings.py, packages/agent-core/src/muad_agent_core/sandbox/spec.py, packages/agent-core/src/muad_agent_core/sandbox/factory.py, packages/agent-core/src/muad_agent_core/sandbox/runner.py, packages/agent-core/src/muad_agent_core/skill/sandboxed.py, tests/agent_core/test_sandbox_runner.py, tests/agent_core/test_sandboxed_skill_executor.py, tests/test_configuration_inventory.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-015-regression",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_core/test_sandbox_runner.py", "tests/agent_core/test_sandboxed_skill_executor.py", "tests/test_configuration_inventory.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

保留应用 `RLIMIT_NPROC`，把默认值从 1024 调整为 **4096**，并接入 `SANDBOX_MAX_PROCESSES` 配置。当前生产 kubelet `podPidsLimit=-1` 且不能修改，本轮不依赖 Pod PID 限额；4096 用来覆盖事故 Pod 的 1,022 UID 线程并给 8→3 节点缩容留余量。Runtime、Worker、草稿和工作区入口共享同一配置来源。

4096 仍是 per-UID 上限，不是单沙箱进程树配额；Pod PID 限额作为后续可选硬化。CPU、文件大小、文件描述符沿用现有策略；`RLIMIT_AS` 保持未设置。

### Checklist

- [x] `RLIMIT_NPROC` 默认值为 4096，`SANDBOX_MAX_PROCESSES` 可显式覆盖。
- [x] 事故 Pod 的 1,022 UID 线程下 bwrap 可启动；1024 不再作为默认。
- [x] CPU、文件大小和文件描述符的现有限制仍生效。
- [x] `podPidsLimit` 不作为本轮前置；后续启用时再单独验证 Pod 级拒绝。
- [x] 配置清单和环境变量示例同步，新增配置有 inventory 回归。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "arch/harness-arch",
    "rule": "沙箱启动的进程上限必须有安全默认值并可配置；当前生产使用 per-UID 上限 4096，不依赖 kubelet Pod PID 限额；Pod PID 限额作为后续可选硬化。",
    "evidence": "事故 Pod 1,022 UID 线程下 4096 可启动、1024 触发 EAGAIN；配置覆盖和 inventory 回归。"
  }
]
```

### Log

- [2026-12-09] created
- [2026-12-09] 现场：15 个节点 `podPidsLimit=-1`，Runtime Pod `pids.max=max`
- [2026-12-09] decision：不删除 RLIMIT；默认 1024→4096，接 `SANDBOX_MAX_PROCESSES`；Pod PID 限额后续可选
- [2026-12-08T21:02:57.871Z] started tests=8658edc03e13

### Verification

- 尚未执行
- 2026-12-08T21:03:05.500Z PASS commands=1/1 executed=1 deduped=0 elapsed=7505ms tests=8658edc03e13 head=14490d183389 dirty=1
  - task-015-regression PASS exit=0
## TASK-016: Worker 槽位释放后即时补位

- **Status**: done
- **Depends**:
- **Source**: audit-remediation.backend.design.md#164-worker-槽位释放后立即补位
- **Scenarios**: S-16, B-01
- **Spec-Refs**: worker/harness-worker, time/harness-time
- **Paths**: apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/infrastructure/wakeup_hint.py, tests/agent_worker/test_capacity_webchat_worker_slots.py, tests/agent_worker/test_scheduled_v2_claim.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-016-regression",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_worker/test_capacity_webchat_worker_slots.py", "tests/agent_worker/test_scheduled_v2_claim.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

实际释放任务槽位后触发本地信号，让领取循环立即用现有 PG 入口尝试补位。保留 Redis 提交通知和轮询兜底，复用当前槽数、调度顺序、锁序和租约语义。处理信号合并、检查期间释放、空队列等待及关闭时取消。

### Checklist

- [x] 一批任务提交完且无新 Redis 消息时，有积压和空槽即可继续领任务。
- [x] 完成、异常和取消收尾都会唤醒，满槽和空队列仍能等待。
- [x] 覆盖信号竞态、并发副本领取、取消、超期与退出清理。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "worker/harness-worker",
    "rule": "Worker 释放本地执行槽后应唤醒既有任务领取入口。唤醒信号只负责调度，领取仍以持久状态、服务端时钟与租约为准。",
    "evidence": "无新增 Redis 消息的积压补位和并发领取回归。"
  }
]
```

### Log

- [2026-12-09] created
- [2026-12-09T02:08:49.522Z] started tests=853a6efaaa5e

### Verification

- 尚未执行
- 2026-12-09T02:09:07.326Z PASS commands=1/1 executed=1 deduped=0 elapsed=17679ms tests=853a6efaaa5e head=3a25d1082ae7 dirty=1
  - task-016-regression PASS exit=0
## TASK-017: 队列深度改用周期采样

- **Status**: done
- **Depends**:
- **Source**: audit-remediation.backend.design.md#165-队列深度移出领取热路径
- **Scenarios**: S-17, B-01
- **Spec-Refs**: worker/harness-worker, arch/harness-arch, time/harness-time
- **Paths**: apps/agent-worker/src/muad_agent_worker/worker/claimer.py, apps/agent-worker/src/muad_agent_worker/main.py, apps/agent-worker/src/muad_agent_worker/metrics.py, tests/agent_worker/test_worker_metrics.py, tests/agent_worker/test_scheduled_v2_claim.py, tests/architecture/test_capacity_webchat_worker_console_metrics.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-017-regression",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_worker/test_worker_metrics.py", "tests/agent_worker/test_scheduled_v2_claim.py", "tests/architecture/test_capacity_webchat_worker_console_metrics.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

移除 `claim_one()` 内的深度查询。通过 Worker 周期观察路径重新采样，复用领取资格谓词和 PG 时钟，保持 `task_queue_depth` 的语义和现有 HPA 接线。失败告警并保留上次成功值，让样本过期可见。

### Checklist

- [x] 领取热路径的 SQL 不包含队列深度查询。
- [x] 周期采样筛选与真实领取一致，覆盖取消、过期、等待和调度槽限制。
- [x] 启动首样本、采样失败和恢复可观测，故障不阻断领取或伪造零值。
- [x] 保留指标原有 HPA 口径，实测记录采样延迟。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "worker/harness-worker",
    "rule": "队列深度观测复用领取资格的业务谓词，并与任务领取的事务和故障路径独立。采样失败不发布失真的队列值。",
    "evidence": "SQL 查询计数、指标口径和采样失败回归。"
  }
]
```

### Log

- [2026-12-09] created
- [2026-12-09T02:11:31.933Z] started tests=9e401c33116e

### Verification

- 尚未执行
- 2026-12-09T02:11:53.765Z PASS commands=1/1 executed=1 deduped=0 elapsed=21705ms tests=9e401c33116e head=27774b345133 dirty=1
  - task-017-regression PASS exit=0
## TASK-018: 共享 PVC 产物元数据登记

- **Status**: done
- **Depends**: TASK-001
- **Source**: audit-remediation.backend.design.md#166-共享-pvc-产物登记
- **Scenarios**: S-18, B-01
- **Spec-Refs**: artifact/harness-skill, api/harness-api, auth/harness-auth, worker/harness-worker, time/harness-time
- **Paths**: apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/infrastructure/task_artifact_client.py, apps/agent-runtime/src/muad_agent_runtime/api/artifacts.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/task_artifacts.py, apps/agent-runtime/src/muad_agent_runtime/application/task_artifact_retention.py, packages/contracts/src/muad_contracts/scheduling.py, packages/artifact-store/src/muad_artifact_store/, tests/agent_worker/test_task_executor.py, tests/agent_runtime/test_scheduled_v2_task_artifacts.py, tests/agent_runtime/test_webchat_task_artifact_delivery.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-018-regression",
    "argv": ["uv", "run", "pytest", "-q", "tests/test_artifact_store_immutable.py", "tests/agent_worker/test_task_executor.py", "tests/agent_runtime/test_scheduled_v2_task_artifacts.py", "tests/agent_runtime/test_webchat_task_artifact_delivery.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

后台 Skill 工作区文件通过内部操作传执行 ID、相对输出名、当前执行身份及所需元数据。Runtime 根据可信 Task 所有权重新定位工作区，复用 TASK-001 的安全文件打开边界，在两个现有 PVC 之间有界复制并校验，复用不可变产物发布和附件版本。纯字节来源保留现有上传能力。按 Runtime → Worker 发布，逆序回滚。

### Checklist

- [x] Worker 的工作区登记请求只传元数据；产物字节不经 HTTP 上传，保持现有大小、摘要、权限与下载契约。
- [x] 块复制阶段不持 PG 事务；发布前在短事务复检 PG 时间、租约代次和取消状态，保持 Task → 产物锁序。
- [x] 覆盖同版本幂等、并发、越界或路径替换、跨租户、取消及失约。
- [x] 覆盖复制失败、事务回滚、结果未知和暂存文件回收，已发布附件独立于 workspace 清理。
- [x] Worker 内存不因登记将整份文件读入；Runtime 按受控缓冲读取；记录混部同负载的实际产物耗时。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "artifact/harness-skill",
    "rule": "登记共享工作区输出时，宿主基于可信执行归属和有效租约定位相对输出文件，经受控读取发布为独立不可变版本；只有版本提交后才产生可下载引用。",
    "evidence": "真实任务元数据登记、租约复检、版本幂等与工作区清理后的下载回归。"
  }
]
```

### Log

- [2026-12-09] created
- [2026-12-09T03:08:47.054Z] started tests=b48ffe18c33a
- [2026-12-09] 补齐块复制与提交前租约复检：`.staging` 受控暂存 + 宽限期回收；Task 行锁先于产物锁；原始字节只经受控缓冲复制。
- [2026-12-09T04:19:37.552Z] reopen: 补块复制、提交前租约复检与 .staging 宽限期回收
- [2026-12-09T04:22:22.800Z] reopen: 补齐块复制、提交前租约复检与 .staging 宽限期回收后的最终验证

### Verification

- 尚未执行
- 2026-12-09T03:09:07.691Z PASS commands=1/1 executed=1 deduped=0 elapsed=20509ms tests=b48ffe18c33a head=88e036f9adec dirty=1
  - task-018-regression PASS exit=0
- 2026-12-09T04:20:01.415Z PASS commands=1/1 executed=1 deduped=0 elapsed=21372ms tests=e0b657610fe3 head=c0776bd11fa6 dirty=1 tests-changed
  - task-018-regression PASS exit=0
- 2026-12-09T04:22:44.011Z PASS commands=1/1 executed=1 deduped=0 elapsed=21032ms tests=e0b657610fe3 head=27bc6c7a484f dirty=1 tests-changed
  - task-018-regression PASS exit=0

## TASK-019: 沙箱启动失败的安全重试

- **Status**: done
- **Depends**: TASK-014, TASK-015
- **Source**: audit-remediation.backend.design.md#168-沙箱启动失败的安全重试
- **Scenarios**: S-19
- **Spec-Refs**: snapshot/harness-snapshot, worker/harness-worker, artifact/harness-skill
- **Paths**: packages/agent-core/src/muad_agent_core/sandbox/spec.py, packages/agent-core/src/muad_agent_core/sandbox/bwrap.py, packages/agent-core/src/muad_agent_core/skill/sandboxed.py, packages/agent-core/src/muad_agent_core/tools/outcome.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-worker/src/muad_agent_worker/worker/execution_outcomes.py, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, tests/agent_core/test_outcome_parser.py, tests/agent_core/test_sandbox_runner.py, tests/agent_core/test_sandboxed_skill_executor.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_execution_outcomes.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-019-regression",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_core/test_outcome_parser.py", "tests/agent_core/test_sandbox_runner.py", "tests/agent_core/test_sandboxed_skill_executor.py", "tests/agent_runtime/test_skill_tools.py", "tests/agent_worker/test_execution_outcomes.py", "tests/agent_worker/test_scheduled_v2_agentic_adapter.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

父进程 spawn 失败和 bwrap 在创建/派生命令前的自身启动失败统一记为 `execution_started=false` 的可安全重试事实。模型宿主（Runtime `execute(target=skill)` 与 Worker 内 Agentic tool）把原始失败和 `retryable=true` 交给模型决定，不自动重发；非模型宿主（Worker scheduled/async Skill）按任务既有 `max_attempts`/退避重试。普通 `NON_RETRYABLE` 失败仍保持 `UNVERIFIED`，除已知 bwrap 启动前缀外不因文本推断放宽。

### Checklist

- [x] 父进程 spawn 与 bwrap 自身 fork/clone/namespace 启动失败标记为未启动；其他 `bwrap:` stderr 不改变事实。
- [x] 模型宿主返回 `retryable=true`/`ALLOW` 和原始 stderr、`output_notice=SANDBOX_START_FAILED`，由模型决定是否重试；不自动重发。
- [x] Worker scheduled/async 对确认未启动失败按既有任务重试预算重试；普通 `NON_RETRYABLE` 失败仍 `UNVERIFIED`。
- [x] `execution_started` 始终随 Worker 结果上报；Agentic 失败结果作为 `ToolResult` 交给模型。
- [x] 覆盖 bwrap 命中、Runtime payload、Worker classify、Agentic、非启动失败不变。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "snapshot/harness-snapshot",
    "ref": "RULE-003",
    "before": "已完成工具调用以持久化的规范结果作为恢复事实。实时与恢复使用同一进展判定，并按调用与消费水位去重。已准备但没有可核实完成或未派发事实的调用视为结果未知。重试门禁基于冻结安全性、受信执行阶段和幂等身份，恢复及同一会话后续运行不能靠变参或换能力入口重做未核实的外部操作。",
    "rule": "已完成工具调用以持久化的规范结果作为恢复事实。实时与恢复使用同一进展判定，并按调用与消费水位去重。已准备但没有可核实完成或未派发事实的调用视为结果未知。重试门禁基于冻结安全性、受信执行阶段和幂等身份，恢复及同一会话后续运行不能靠变参或换能力入口重做未核实的外部操作。识别到沙箱命令未启动（父进程 spawn 失败，或 bwrap 在创建/派生命令前失败；bwrap 按 stderr 前缀识别，子进程可伪造，产品接受该风险）是受信执行阶段事实，可作为安全重试例外：模型宿主把该事实以 retryable 暴露给模型决定，非模型宿主按任务重试预算重试；已进入命令后的失败仍按冻结安全性分流，除已知 bwrap 启动前缀外，不得从普通 stderr 推断未启动。",
    "evidence": "TASK-019 用父进程 spawn 和 bwrap fork/clone 前缀回归模型决定与 Worker 重试；bwrap 前缀伪造风险接受；普通非零退出仍按原安全性分流。"
  },
  {
    "id": "DELTA-002",
    "op": "add",
    "target": "worker/harness-worker",
    "rule": "Worker 的 Skill 任务重试裁决先看识别到的未启动事实：父进程 spawn 失败，或 bwrap 在创建/派生命令前失败（按 stderr 前缀识别）时，即使冻结 retry_safety 为 NON_RETRYABLE 也按可重试失败计入任务重试预算；进入命令后的失败仍按冻结安全性分流，除已知 bwrap 启动前缀外不得用普通 stderr 推断未启动。",
    "evidence": "TASK-019 的 Worker classify 与任务重试用例；bwrap 前缀伪造风险接受；普通 NON_RETRYABLE 失败仍为 UNVERIFIED。"
  }
]
```

### Log

- [2026-12-09] created
- [2026-12-09] 实现窄模式 bwrap 启动失败识别；模型宿主交回 `retryable=true/ALLOW`，Worker 按 `max_attempts` 重试；普通失败不变。
- [2026-12-09T06:09:23.239Z] started tests=231b6c357de6
- [2026-12-09T06:13:11.993Z] reopen: 完成窄模式识别与模型决定/Worker 预算重试后复跑
- [2026-12-09] review 对齐：接受 bwrap stderr 前缀启发式与子进程伪造风险，保留启动失败重试；checklist/evidence 与代码一致；catalog retryable 改为 true。

### Verification

- 尚未执行
- 2026-12-09T06:12:22.439Z PASS commands=1/1 executed=1 deduped=0 elapsed=9321ms tests=231b6c357de6 head=3f2385487cdd dirty=1
  - task-019-regression PASS exit=0
- 2026-12-09T06:13:20.920Z PASS commands=1/1 executed=1 deduped=0 elapsed=8738ms tests=231b6c357de6 head=3f2385487cdd dirty=1
  - task-019-regression PASS exit=0

## TASK-020: Review P1（Skill 长行分页、调度 drain）

- **Status**: done
- **Depends**:
- **Source**: 2026-12-09 review follow-up
- **Scenarios**: S-11, S-08
- **Spec-Refs**: artifact/harness-skill, worker/harness-worker
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/skill_resources.py, apps/agent-worker/src/muad_agent_worker/scheduler/service.py, tests/agent_core/test_skill_context_window.py, tests/agent_worker/test_scheduler.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_agentic_skill_argv.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "review-p1-skill-pagination",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_core/test_skill_context_window.py", "tests/agent_runtime/test_skill_tools.py", "tests/agent_worker/test_agentic_skill_argv.py"],
    "timeout": 600,
    "parallel": false
  },
  {
    "id": "review-p1-scheduler-drain",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_worker/test_scheduler.py"],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

修复 review P1：`line_page` 遇到放不进字节预算的行时直接跳过，但 `next_offset` 只按已返回行推进，导致丢行和跨页重复；改为遇到首个超限行即停止本页，`next_offset` 只按已消费行推进，后续页从该行继续，不跳过。调度 drain 的内层循环按 `run_due` 选中的行数判断进展，revision 缺失/非法 recurrence 的 `_process` 返回 None 时不推进 `next_fire_at`，会被同一 drain 反复选中；改为共享 exclude 集合 + 每轮实际处理数，保证无进展时退出本轮 drain，下个 poll 再记录一次，不形成热循环。补超长行和删除 revision/非法 recurrence 的回归。

### Checklist

- [x] 超长行不再静默跳过；`next_offset` 按已消费行推进，offset 0/1 不出现 C/D 丢失或重复。
- [x] 调度 drain 使用共享 exclude，`run_due` 返回本轮新处理数；无进展 schedule 不会热循环。
- [x] 回归测试通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09] 实现：line_page 遇到超限行截断本页；scheduler drain 共享 seen + 按本轮处理数退出；补超长行与 revision 缺失测试。
- [2026-12-09T11:00:56.078Z] started tests=7881be6e6dc7

### Verification

- 尚未执行
- 2026-12-09T11:11:07.955Z PASS commands=2/2 executed=2 deduped=0 elapsed=43684ms tests=dcbe68dc2c4d head=e91d564ea4c2 dirty=1 tests-changed
  - review-p1-skill-pagination PASS exit=0
  - review-p1-scheduler-drain PASS exit=0

## TASK-021: Review P2（草稿沙箱限制、内存确认取消、资源搜索上限、锁后时钟）

- **Status**: done
- **Depends**: TASK-020
- **Source**: 2026-12-09 review follow-up
- **Scenarios**: S-11, S-15, S-06
- **Spec-Refs**: artifact/harness-skill, snapshot/harness-snapshot, time/harness-time
- **Paths**: packages/agent-core/src/muad_agent_core/skill/draft_shell.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_shell.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_confirmation.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_proposals.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/materialization.py, tests/agent_runtime/test_draft_tools.py, tests/agent_runtime/test_memory_redesign_confirmation.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_agentic_skill_argv.py, tests/agent_runtime/test_cancellation.py, tests/agent_runtime/test_capacity_webchat_clock_lease.py, tests/agent_runtime/test_tool_result_materialization.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "review-p2-correctness",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_core/test_draft_shell_limits.py", "tests/agent_runtime/test_draft_tools.py", "tests/agent_runtime/test_memory_redesign_confirmation.py", "tests/agent_runtime/test_skill_tools.py", "tests/agent_worker/test_agentic_skill_argv.py", "tests/agent_runtime/test_cancellation.py", "tests/agent_runtime/test_capacity_webchat_clock_lease.py", "tests/agent_runtime/test_tool_result_materialization.py"],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

- `DraftShellRunner` 改收完整 `SandboxLimits`，Runtime 草稿入口用 `sandbox_limits_from_settings` 装配，`SANDBOX_MAX_PROCESSES` 对草稿生效。
- `MemoryConfirmationService.propose` 在 `locked_confirmation_execution` 返回 `cancelled=True` 时终止本次记忆写入并释放 suspend slot，不再保存记忆或生成确认。
- Runtime `search_skill_resource` 的 `context_lines` 增加 `MAX_CONTEXT_LINES` 上限并返回 `COMMON_VALIDATION_ERROR`；Worker `read_skill_resource` 的 `limit_lines` 增加 `MAX_RESOURCE_PAGE_LINES` 上限，schema 同步 `maximum`。
- `locked_confirmation_execution`、`try_wait`、`materialization._commit` 在行锁后重新取 `statement_timestamp` 做二次 fence；锁等待跨过租约/期限时拒绝过期执行。代价是每条锁路径一次轻量 PG 查询，不在 delta/token 热路径。

### Checklist

- [x] 草稿 shell 使用同一 `SandboxLimits`（含 `max_processes`），配置覆盖生效。
- [x] 已取消 Run 的 `propose` 不保存记忆、不生成确认、不占 slot。
- [x] Runtime/Worker 资源读取上限与 schema 一致；超限返回明确参数错误。
- [x] 锁后二次 fence 生效；现有取消/租约/materialization 回归通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09T11:22:27.731Z] started tests=1f203b0b52b0

### Verification

- 尚未执行
- 2026-12-09T11:33:26.564Z PASS commands=1/1 executed=1 deduped=0 elapsed=69766ms tests=13be056f637c head=242fa3bf0d6d dirty=1 tests-changed
  - review-p2-correctness PASS exit=0

## TASK-022: Review P2 性能（ReplyStore 续期、耗尽结算节拍）

- **Status**: done
- **Depends**: TASK-021
- **Source**: 2026-12-09 review follow-up
- **Scenarios**: S-07, S-19
- **Spec-Refs**: im/harness-im, worker/harness-worker
- **Paths**: apps/im-connector/src/muad_im_connector/reply_store.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_pump.py, tests/im_connector/test_reply_store_ttl.py, tests/agent_runtime/test_message_delivery_settle_interval.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "review-p2-performance",
    "argv": ["uv", "run", "pytest", "-q", "tests/im_connector/test_reply_store_ttl.py", "tests/agent_runtime/test_message_delivery_settle_interval.py", "tests/agent_runtime/test_message_delivery.py", "tests/agent_runtime/test_capacity_webchat_delivery_pump.py"],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

`ReplyStore` 的 `resolve_message/route/stream` 只在剩余 TTL 不超过一半（或旧记录缺 TTL）时续期，避免每个 delta 都额外 HSET+EXPIRE；`mark_finished` 的终态 HGET 保持。`MessageDeliveryPump.claim_due` 的 `settle_exhausted_deliveries` 改为 30 秒维护节拍，不再每个领取 tick 全量扫描 PENDING；领取语义、租约和结算结果不变。

### Checklist

- [x] TTL 高于一半时不续期；低于一半/缺 TTL 时仍续期。
- [x] 投递泵耗尽结算按低频节拍运行，不随每次领取执行。
- [x] 现有投递/ReplyStore 回归通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09] 实现：ReplyStore 半 TTL 续期；耗尽结算 30s 维护节拍；补 TTL 边界与结算节拍测试。
- [2026-12-09T11:37:48.416Z] started tests=54467e03c1a0

### Verification

- 尚未执行
- 2026-12-09T11:38:18.572Z PASS commands=1/1 executed=1 deduped=0 elapsed=20876ms tests=54467e03c1a0 head=d982aaccb664 dirty=1
  - review-p2-performance PASS exit=0

## TASK-023: Review P3（路径安全、资源索引、指标与文档）

- **Status**: done
- **Depends**: TASK-022
- **Source**: 2026-12-09 review follow-up
- **Scenarios**: S-01, S-11, S-12
- **Spec-Refs**: artifact/harness-skill, logging/harness-log, im/harness-im
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/path_safety.py, packages/skill-sdk/src/muad_skill_sdk/skill_resources.py, apps/agent-worker/src/muad_agent_worker/metrics.py, packages/common/src/muad_common/draft_testing.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/skill_draft_store.py, .code-flow/tasks/2026-12-06/audit-remediation/audit-remediation.md, tests/agent_core/test_skill_output_path.py, tests/agent_core/test_skill_context_window.py, tests/agent_worker/test_metrics.py, tests/agent_worker/test_worker_metrics.py, tests/console_platform/test_skill_draft_diagnostics.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "review-p3",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_core/test_skill_output_path.py", "tests/agent_core/test_skill_context_window.py", "tests/agent_worker/test_metrics.py", "tests/agent_worker/test_worker_metrics.py", "tests/console_platform/test_skill_draft_diagnostics.py"],
    "timeout": 600,
    "parallel": false
  }
]
```

### Description

- `assert_no_symlink_chain` 先用未解析 root 计算绝对 target 的 relative，兼容 macOS `/var` → `/private/var` 等部署侧符号链接；越界仍拒绝。
- `resource_index` 不跟随文件 symlink，索引只列普通文件；读取路径仍走 `resolve_resource`。
- Worker 指标 `message_outbox_settings_failures_total` 补齐 `_total` 后缀。
- `draft-tests` 字面量收敛到 `muad_common.draft_testing.DRAFT_TESTS_DIR`，Console 草稿存储引用同一常量。
- TASK-012 文档标题/Skip-Reason 改为“已实现，基础 ingress 未暴露”，与 `webhook.py` 的有界读取一致。

### Checklist

- [x] 绝对 target 经部署侧符号链接 root 不误报越界；越界仍拒绝。
- [x] 资源索引不跟随 symlink；Worker 指标命名与文档口径一致。
- [x] `draft-tests` 常量单一来源；TASK-012 文档与代码一致。
- [x] 相关回归测试通过。

### Spec Delta

```json
[]
```

### Log

- [2026-12-09] created
- [2026-12-09] 实现：路径 relative 兼容符号链接 root；索引跳过 symlink；指标 `_total`；draft-tests 常量；TASK-012 文档对齐。
- [2026-12-09T11:42:28.714Z] started tests=d14c05196be5

### Verification

- 尚未执行
- 2026-12-09T11:42:33.233Z PASS commands=1/1 executed=1 deduped=0 elapsed=4389ms tests=d14c05196be5 head=ffd242af2d5c dirty=1
  - review-p3 PASS exit=0
