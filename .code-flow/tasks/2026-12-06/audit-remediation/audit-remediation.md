---
{"version":1,"requirement":"audit-remediation"}
---
# Tasks: 审计修复（2026-12-06）

> 设计：`audit-remediation.backend.design.md`。场景：`audit-remediation.scenarios.md`。  
> 本任务文档只覆盖已确认范围；不修项见设计 §2.2。TASK-012 是条件项。  
> 原 TASK-004（WeCom SDK 日志脱敏）按用户决定不修，已移除；编号保留空缺，不重排。

## 依赖批次

- **第一批（可并行）**：TASK-001、002、003、005、007、008、009、010、012。
- **第二批**：TASK-006（依赖 TASK-005，同一 `materialization.py`）、TASK-011（依赖 TASK-001/003，同一 Skill 包/工具面）。

## TASK-001: Skill 输出与草稿路径安全

- **Status**: draft
- **Depends**:
- **Source**: audit-remediation.backend.design.md#4.1-skill-输出目录-symlink-逃逸、#4.2-skill-草稿目录-symlink-写入
- **Scenarios**: S-01, S-02
- **Spec-Refs**: artifact/harness-skill, secret/harness-secret
- **Paths**: packages/agent-core/src/muad_agent_core/skill/contracts.py, packages/agent-core/src/muad_agent_core/skill/draft_shell.py, apps/agent-worker/src/muad_agent_worker/worker/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/output_service.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/skill_draft_store.py, tests/agent_core/test_sandboxed_skill_executor.py, tests/console_platform/test_skill_draft_diagnostics.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "skill-path-security",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_core/test_sandboxed_skill_executor.py", "tests/console_platform/test_skill_draft_diagnostics.py", "tests/agent_core/test_skill_output_path.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

给 `collect_outputs` 和 `_register_outputs` 增加可信 workspace 根校验：从 workspace 根到输出目录逐级 `lstat`，拒绝任何 symlink；resolve 后必须等于宿主机创建的预期路径。草稿存储同样校验 `draft_dir` 及其祖先，写文件使用 `O_NOFOLLOW`。正常输出、正常草稿读写和现有测试不回归；失败路径返回明确错误码并记指标。

### Checklist

- [ ] symlink 输出根被拒绝，canary 文件不登记为 artifact。
- [ ] symlink 草稿目录写入返回 `DRAFT_PATH_INVALID`，目标文件不变。
- [ ] 正常 Skill 输出和正常草稿读写不回归。
- [ ] 新增测试覆盖目录根 symlink、子项 symlink 和正常路径。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created

### Verification

- 尚未执行

## TASK-002: Internal Channel 服务身份与 token 比较

- **Status**: draft
- **Depends**:
- **Source**: audit-remediation.backend.design.md#4.3-internal-channel-三个端点缺少服务身份、#4.6-内部服务-token-非常量时间比较
- **Scenarios**: S-03
- **Spec-Refs**: api/harness-api, auth/harness-auth
- **Paths**: apps/console-platform/backend/src/muad_console_platform/api/internal_channel.py, apps/console-platform/backend/src/muad_console_platform/application/runtime_credentials.py, tests/console_channel/test_channel_resolve_api.py, tests/console_channel/test_channel_bind_api.py, tests/console_channel/test_channel_skills_api.py, tests/console_internal/test_runtime_credentials.py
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

给 `resolve`、`bind`、`skills` 三个内部端点加 `InternalServiceDep`（或 router 级依赖）；`require_service_identity` 改用 `hmac.compare_digest`。真实 Gateway 已经发送 `X-Internal-Service`，不改调用协议。补无 header、错误 token、正确 token 三种测试。

### Checklist

- [ ] 三个端点不带 `X-Internal-Service` 返回 403。
- [ ] 错误 token 返回 403，正确 token 保持现有行为。
- [ ] `require_service_identity` 使用常量时间比较。
- [ ] 现有 Channel 测试显式传 header，不依赖 conftest 全局注入。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created

### Verification

- 尚未执行

## TASK-003: 空 platforms 默认关闭平台会话

- **Status**: draft
- **Depends**:
- **Source**: audit-remediation.backend.design.md#4.4-空-platforms-获得全部平台会话
- **Scenarios**: S-04
- **Spec-Refs**: platform/harness-project-platform, artifact/harness-skill
- **Paths**: packages/platform-sdk/src/muad_platform_sdk/skill_access.py, packages/platform-sdk/src/muad_platform_sdk/skill_bridge.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_shell.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, tests/platform_sdk/test_skill_bridge.py, tests/agent_runtime/test_skill_tools.py, tests/agent_runtime/test_draft_shell_platform_identity.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "platform-scope",
    "argv": ["uv", "run", "pytest", "-q", "tests/platform_sdk/test_skill_bridge.py", "tests/agent_runtime/test_skill_tools.py", "tests/agent_runtime/test_draft_shell_platform_identity.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

`SkillPlatformContext` 在 `platform_keys` 为空且 `scope=AUTO` 时改为 `NONE`。空 `platforms` 只关闭平台会话，不影响 `execute`/`workspace`/脚本/MCP。显式 `legacy_mode` 才保留发现全部的行为；模型参数不能触发。发布前只审计“使用 `session-manager` 且未声明 platforms”的 Skill。

### Checklist

- [ ] 空 `platforms` 的 Skill 仍能执行 workspace/execute。
- [ ] 空 `platforms` 调 `session-manager get-state` 返回 `PLATFORM_ACCESS_UNAVAILABLE`。
- [ ] 声明了平台的 Skill 只拿到声明范围内的平台。
- [ ] `legacy_mode` 测试保持旧行为，不进入生产默认路径。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created

### Verification

- 尚未执行

## TASK-005: Run 取消/park 与 DB 时钟

- **Status**: draft
- **Depends**:
- **Source**: audit-remediation.backend.design.md#5.1-取消与-park-竞争、#5.10-租约迟到判定使用宿主时钟
- **Scenarios**: S-06
- **Spec-Refs**: snapshot/harness-snapshot, time/harness-time
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/continuation_service.py, apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/materialization.py, apps/agent-runtime/src/muad_agent_runtime/application/tool_result_receipts.py, tests/agent_runtime/test_cancellation.py, tests/agent_runtime/test_stream_cancel_midway.py, tests/agent_runtime/test_late_background_result.py, tests/agent_runtime/test_tool_result_materialization.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "run-cancel-and-clock",
    "argv": ["uv", "run", "pytest", "-q", "tests/agent_runtime/test_cancellation.py", "tests/agent_runtime/test_stream_cancel_midway.py", "tests/agent_runtime/test_late_background_result.py", "tests/agent_runtime/test_tool_result_materialization.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

`try_wait` 和 `locked_confirmation_execution` 在行锁后检查 `cancel_requested`，有标记就直接收尾为 `CANCELLED`，不进入 `WAITING_*`。租约和迟到判定改用 `database_now(session)`，每个事务/批次取一次，不读平台设置、不增加每请求查询。

### Checklist

- [ ] 取消与 park 竞争时 Run 终态为 `CANCELLED`，会话可立即接收新消息。
- [ ] Human Question suspend 同样处理。
- [ ] 迟到判定使用 PG 时钟；宿主时钟偏差测试通过。
- [ ] 现有取消、流取消、迟到结果测试不回归。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created

### Verification

- 尚未执行

## TASK-006: 迟到结果物化泄漏与锁序

- **Status**: draft
- **Depends**: TASK-005
- **Source**: audit-remediation.backend.design.md#5.3-迟到结果物化泄漏文件、#5.9-late-materialization-与-event-batcher-锁序相反
- **Scenarios**: S-07
- **Spec-Refs**: snapshot/harness-snapshot, worker/harness-worker
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/async_tools/materialization.py, apps/agent-runtime/src/muad_agent_runtime/application/event_batcher.py, tests/agent_runtime/test_late_background_result.py, tests/agent_runtime/test_tool_result_materialization.py, tests/agent_runtime/test_late_materialization_concurrency.py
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

`materialize_late_results` 在 `_commit_late` 返回 0 或抛异常时都 `discard_prepared`，并记 warning/指标。`_commit_late` 改用 `lock_run_source`（Conversation → Run），与 event batcher 同序，消除死锁。并发测试覆盖两个副本争抢同一批迟到结果。

### Checklist

- [ ] 输家不留下没有 artifact 行的临时文件。
- [ ] 非 late 物化和正常 late 物化不回归。
- [ ] 并发终态事件与 late result 不死锁，批内其他 Run 不失败。
- [ ] 丢弃路径有 warning 或指标。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created

### Verification

- 尚未执行

## TASK-007: 投递 outbox、监督器与耗尽状态

- **Status**: draft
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

设置故障不消耗 outbox attempts；连续失败用独立指标/告警。投递循环每完成一条就 `record_loop_tick`，避免监督器把整批慢投递当停摆。耗尽的 `PENDING` 投递结算为 `FAILED`，带明确错误码，不再永久悬挂。

### Checklist

- [ ] 设置故障 10 次后 attempts 不增长；恢复后成功投递。
- [ ] 20 条慢投递不被监督器中途取消，不重复发送。
- [ ] 达到 attempts 上限的 PENDING 行变为 FAILED，指标可见。
- [ ] 有 lease 的崩溃预留仍按原逻辑结算。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created

### Verification

- 尚未执行

## TASK-008: 调度 DST 与到期积压

- **Status**: draft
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

`_next_fireable`/`_walk` 改用本地壁钟游标，DST gap 不再吞掉下一个真实本地槽。`run_due` 固定本轮 `moment` 持续 drain，避免积压尾部在后续 tick 被误判 MISFIRE；本轮缓存 tenant settings，减少重复读取。

### Checklist

- [ ] 纽约 2026-03-08 每小时 cron 在 03:00 触发。
- [ ] 1,000 条 09:00 due 全部产生 Fire，没有 MISFIRE。
- [ ] `occurrence_count` 和 `max_occurrences` 在 gap 场景不偏移。
- [ ] 单条失败不影响同轮其他 Schedule。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created

### Verification

- 尚未执行

## TASK-009: 嵌套 Batch 与混合消息

- **Status**: draft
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

`_cas_parent` 成功后调用 `settle_child`，让嵌套 BATCH 聚合向上传播。`inbound_batch._merge` 合并批次内所有非空文字，不再只取 primary；混合消息的 caption 不再丢失。

### Checklist

- [ ] 嵌套 BATCH 外层父任务最终 COMPLETED。
- [ ] 先文字、后“文字+图片”的合并事件包含两段文字。
- [ ] 单层 batch 和纯媒体消息不回归。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created

### Verification

- 尚未执行

## TASK-010: 长 Run 的 WeCom 回复目标

- **Status**: draft
- **Depends**:
- **Source**: audit-remediation.backend.design.md#5.12-长-run-丢失-wecom-回复目标
- **Scenarios**: S-11
- **Spec-Refs**: im/harness-im
- **Paths**: apps/im-connector/src/muad_im_connector/reply_store.py, apps/im-connector/src/muad_im_connector/outbound.py, tests/im_connector/test_outbound_frame_pacing.py, tests/im_connector/test_reply_store_ttl.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "wecom-reply-target-ttl",
    "argv": ["uv", "run", "pytest", "-q", "tests/im_connector/test_outbound_frame_pacing.py", "tests/im_connector/test_reply_store_ttl.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

`ReplyStore` 的 message target TTL 至少覆盖最大 run/task 期限，并在每次 delta/terminal 使用时刷新。超过 5 分钟的长 Run 仍复用原回复目标；target 丢失时保留 `send_active` 兜底但显式记 `REPLY_REF_EXPIRED`。

### Checklist

- [ ] 6 分钟 Run 的最终答案复用原 stream。
- [ ] 原 stream 被 finish，没有悬挂气泡。
- [ ] target 丢失时兜底和指标仍可见。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created

### Verification

- 尚未执行

## TASK-011: Skill 上下文索引、分页与搜索

- **Status**: draft
- **Depends**: TASK-001, TASK-003
- **Source**: audit-remediation.backend.design.md#6-c-批skill-上下文编号-20 的 6.1–6.8
- **Scenarios**: S-11
- **Spec-Refs**: artifact/harness-skill
- **Paths**: packages/skill-sdk/src/muad_skill_sdk/skill_package.py, packages/agent-core/src/muad_agent_core/skill/, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-worker/src/muad_agent_worker/worker/agentic_skills.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/skill_validator.py, tests/agent_runtime/test_skill_tools.py, tests/agent_worker/test_agentic_skill_argv.py, tests/console_skill/test_validator_boundaries.py, tests/agent_core/test_skill_context_window.py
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

`load_skill` 增加有界资源索引（path/size/kind/headings/preview）；`read_skill_resource` 增加按行分页，返回 `truncated`/`next_offset_line`/`total_lines`；新增 `search_skill_resource` 字面量搜索。`SKILL.md` 使用可配置硬安全上限（默认 1 MiB），64 KiB 告警；新导入超限拒绝，历史 artifact 返回前缀 + `truncated`。包大小限制不变。

### Checklist

- [ ] 10 MB reference 返回索引，搜索命中，分页读完整。
- [ ] 小 Skill 的 `load_skill`/`read_skill_resource` 行为与现在一致。
- [ ] 超大 `SKILL.md` 新导入拒绝；历史不 OOM。
- [ ] 二进制 asset 不被当文本读；索引有界。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created

### Verification

- 尚未执行

## TASK-012: Webhook body 有界读取（条件）

- **Status**: draft
- **Depends**:
- **Source**: audit-remediation.backend.design.md#7-条件项webhook-body编号-15
- **Scenarios**: S-12
- **Spec-Refs**: im/harness-im, api/harness-api
- **Paths**: apps/im-gateway/src/muad_im_gateway/api/webhook.py, tests/gateway/test_webhook_channel.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "webhook-body-limit",
    "argv": ["uv", "run", "pytest", "-q", "tests/gateway/test_webhook_channel.py"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

条件项：只有 webhook 路由对外暴露时才实施。先检查 `Content-Length`，再分块读取；达到 `MAX_EVENT_BODY_BYTES` 立即中止并返回 413/校验错误。保持 1 MB 默认上限；如果真实提供方更大，做成配置。正常签名请求不回归。

### Checklist

- [ ] `Content-Length` 超限不读 body，直接拒绝。
- [ ] chunked 超限在达到上限时中止，内存不增长。
- [ ] 正常 payload 仍被接受。
- [ ] 未对外暴露时可标记为 blocked/deferred，不进入第一批发布。

### Spec Delta

```json
[]
```

### Log

- [2026-12-06] created

### Verification

- 尚未执行
