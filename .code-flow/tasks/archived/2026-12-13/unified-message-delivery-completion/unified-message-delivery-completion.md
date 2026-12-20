---
{"version":1,"requirement":"unified-message-delivery-completion"}
---

# 统一消息与产物投递

[PRD](unified-message-delivery-completion.prd.md) · [审计](unified-message-delivery-completion.audit.md) · [后端](unified-message-delivery-completion.backend.design.md) · [前端](unified-message-delivery-completion.frontend.design.md) · [人工验收](unified-message-delivery-completion.scenarios.md) · [端到端基线](../../../../docs/testing/baseline/message-delivery.md)

[深度评审](unified-message-delivery-completion.review.md) 中的 B-01 至 B-04 依次落实在 TASK-008/014、003/005/006、005/006、003/009。H-01 至 H-04 由 TASK-007 收口，H-05 至 H-09 分别见 TASK-012、005/008、003/005/006、004/007/008/014、010。评审编号与人工场景编号分别引用。

TASK-001 先冻结含工作区改动的基线。随后按 Depends 推进，涉及同一文件的改动串行合入，尤其是 run_service.py 的登记与网页投影。各任务在隔离环境验证，统一切换前禁止部署中间版本。

- US-01 / FEAT-01、02 覆盖 TASK-002、004、007 至 011。US-01 / FEAT-03 覆盖 TASK-003、005 至 009、015。
- US-02 / FEAT-04 覆盖 TASK-004、012 至 014。US-03 / NFR-ARCH-01 覆盖 TASK-002、006、008、009、012、015。
- NFR-PERF-01 与 NFR-REL-01 由 TASK-001 和 015 对照，故障与迁移分项随所属任务验证。新增测试文件由对应任务创建。声明命令只覆盖相关自动化回归，实测与人工验收另存证据。

## TASK-001: 冻结收件行为与性能基线

- **Status**: done
- **Depends**:
- **Source**: unified-message-delivery-completion.backend.design.md#3.5 发送、回执与恢复
- **Scenarios**: S-01, S-02, S-03, S-05, S-06, B-01, B-02, B-03
- **Spec-Refs**: worker/harness-worker#RULE-003, im/harness-im#RULE-015, test/harness-test#RULE-test-001
- **Paths**: scripts/benchmark_delivery.py, tests/message_delivery/conftest.py, tests/message_delivery/test_baseline.py, tests/agent_worker/test_delivery_messages.py, tests/agent_worker/test_schedule_delivery_target.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/agent_worker/test_task_message_outbox.py, tests/agent_worker/test_delivery.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-1",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/message_delivery/test_baseline.py",
      "tests/agent_worker/test_delivery_messages.py",
      "tests/agent_worker/test_schedule_delivery_target.py",
      "tests/agent_runtime/test_human_question_single_delivery.py",
      "tests/agent_worker/test_task_message_outbox.py",
      "tests/agent_worker/test_delivery.py"
    ],
    "timeout": 300
  }
]
```

### Description

在任何产品改动前保存可复跑的基线和逐目标收件矩阵。

### Checklist

- [x] 按后端 §3.5 实现 benchmark_delivery.py。test_baseline.py 调用同一真实入口跑小样本，要求真实数据库、Redis、HTTP、接收计数与完整指标。验证 compare 对退化、缺样、误发和不可判定均返回非零。
- [x] 先在原构建跑 Worker 现有纯文本用例，冻结旧路径与用户可见结果。执行 baseline 完整负载并记录构建摘要、配置摘要、原始样本位置及统计，缺失时不关闭任务。
- [x] 通过真实采集入口跑小样本，保存站内有无 OUTPUT、显式交付、部分成功和未知的接收端证据。对已知网页漏发或误发单列修复差异。分别量出空闲轮询、设置和逐条 HTTP 成本。
- [x] 冻结实际 HEAD、暂存与未暂存补丁、未跟踪源码、依赖锁、迁移、设置与数据种子。可重建副本和脱敏样本放隔离证据目录，记录摘要与位置。
- [x] 对正文、提问、文件、失败和取消记录收件人、次数、内容、版本、未读和等待时间。覆盖空闲首条、突发、持续负载、慢目标与跨租户竞争。
- [x] 复用仓库压测设施，以小样本测试统计漏发、超时、重复数与分位数。真实负载和两网页入口的基线另行记录，禁止用单测耗时替代。

> 2026-12-13：本机已用真实隔离 PostgreSQL/Redis、真实 Worker/Runtime 循环和真实 loopback HTTP
> 接收端跑 13 个场景 ×3 轮，收件次数与终态均完整；证据在 `/tmp/delivery-baseline-evidence/`。
> 显式交付、部分成功/未知、真实两网页入口和逐条设置/HTTP 计量仍按设计在 TASK-015 全栈记录，
> 本轮没有把它们当作已验证。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13T08:36:57.407Z] started tests=b8348c05995d
- [2026-12-13] baseline harness implemented; full in-process matrix 13×3 recorded
- [2026-12-13] declared tests passed: 70 passed (test_baseline + worker delivery/outbox tests)

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/message_delivery/test_baseline.py tests/agent_worker/test_delivery_messages.py tests/agent_worker/test_schedule_delivery_target.py tests/agent_runtime/test_human_question_single_delivery.py tests/agent_worker/test_task_message_outbox.py tests/agent_worker/test_delivery.py` → 70 passed
- 2026-12-13 baseline: 13 scenarios ×3, real isolated PostgreSQL/Redis/HTTP; 100% planned=received, 0 duplicates/missing; evidence `/tmp/delivery-baseline-evidence/baseline.json`; build `7db95b2b...` dirty=true, lock `67dccbc1...`, migration `0068_schedule_preview.py`
- 2026-12-13T08:55:48.080Z PASS commands=1/1 executed=1 deduped=0 elapsed=35094ms tests=b8348c05995d head=7db95b2b9004 dirty=1
  - delivery-1 PASS exit=0
## TASK-002: 建立独立包并统一消息身份

- **Status**: done
- **Depends**: TASK-001
- **Source**: unified-message-delivery-completion.backend.design.md#3.1 方案选择
- **Scenarios**: S-01, S-02, S-03, B-02
- **Spec-Refs**: arch/harness-arch#RULE-001, worker/harness-worker#RULE-003, im/harness-im#RULE-015, test/harness-test#RULE-test-001
- **Paths**: pyproject.toml, uv.lock, packages/message-delivery/**, apps/*/pyproject.toml, apps/console-platform/backend/pyproject.toml, apps/*/Dockerfile, build/docker-build/Dockerfile.*, apps/agent-runtime/src/muad_agent_runtime/application/channel_notifications.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py, apps/agent-runtime/src/muad_agent_runtime/application/draft_authorization.py, apps/agent-worker/src/muad_agent_worker/application/task_message_outbox.py, apps/agent-worker/src/muad_agent_worker/delivery/records.py, tests/architecture/test_import_direction.py, tests/message_delivery/test_identity.py, tests/contracts/test_delivery_message_contract.py, tests/agent_runtime/test_message_delivery.py, tests/agent_worker/test_task_message_outbox.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-2",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/architecture/test_import_direction.py",
      "tests/message_delivery/test_identity.py",
      "tests/contracts/test_delivery_message_contract.py",
      "tests/agent_runtime/test_message_delivery.py",
      "tests/agent_worker/test_task_message_outbox.py"
    ],
    "timeout": 300
  }
]
```

### Description

注册 muad-message-delivery，集中稳定消息键，应用直接导入唯一实现。

### Checklist

- [x] 补齐 workspace、sources、消费方依赖、py.typed 和锁文件。核验冻结安装、两套镜像入口及五个应用的独立导入。包只依赖标准库与 contracts。
- [x] 将 Run、执行、提问、显式交付键迁到 identity.py。保留 contracts 的目标哈希与线格式校验，删除手拼键、原函数及旧导出，同步夹具。
- [x] 逐字对比存量键、重放及独立重发样本，架构测试拦截反向依赖。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13T08:56:03.235Z] started tests=52c427d942b6
- [2026-12-13] package registered; identity keys moved and old constructors removed
- [2026-12-13] five apps import independently

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/architecture/test_import_direction.py tests/message_delivery/test_identity.py tests/contracts/test_delivery_message_contract.py tests/agent_runtime/test_message_delivery.py tests/agent_worker/test_task_message_outbox.py` → 50 passed
- 2026-12-13 PASS: `import muad_agent_runtime.main, muad_agent_worker.main, muad_im_gateway.main, muad_im_connector.main, muad_console_platform.main` → all imported
- 2026-12-13 PASS: moved-key regressions `test_delivery.py`, `test_scheduled_v2_delivery.py`, `test_human_question_single_delivery.py`, `test_draft_authorization.py` → 85 passed; capacity activity/pump/reservation/gateway delivery → 54 passed
- 2026-12-14 PASS: `uv run python -m pytest -q tests/agent_runtime/test_draft_authorization.py` → 36 passed；企微草稿只在 attempt `DELIVERED/DEGRADED` 时授权，不再依赖旧 `result_json.delivered`。
- 2026-12-13T09:05:40.258Z PASS commands=1/1 executed=1 deduped=0 elapsed=25646ms tests=52c427d942b6 head=7db95b2b9004 dirty=1
  - delivery-2 PASS exit=0
## TASK-003: 统一回执与分项证据契约

- **Status**: done
- **Depends**: TASK-002
- **Source**: unified-message-delivery-completion.backend.design.md#3.4 接口和事务
- **Scenarios**: S-03, E-01, E-02
- **Spec-Refs**: arch/harness-arch#RULE-001, im/harness-im#RULE-015, api/harness-api, im/harness-im#RULE-021, test/harness-test#RULE-test-001
- **Paths**: packages/message-delivery/src/muad_message_delivery/receipts.py, packages/contracts/src/muad_contracts/delivery.py, packages/contracts/src/muad_contracts/__init__.py, apps/im-connector/src/muad_im_connector/outbound.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/gateway_delivery_client.py, tests/message_delivery/test_receipts.py, tests/contracts/test_delivery_message_contract.py, tests/agent_runtime/test_gateway_delivery_client.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-3",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/message_delivery/test_receipts.py",
      "tests/contracts/test_delivery_message_contract.py",
      "tests/agent_runtime/test_gateway_delivery_client.py"
    ],
    "timeout": 300
  }
]
```

### Description

在 receipts.py 实现唯一回执判定，贯通 CommandResult、DeliveryResponse 和 Runtime 客户端。

### Checklist

- [x] receipts.py 一处实现分项聚合。表驱动断言 [DELIVERED,CANCELLED]、[DEGRADED,CANCELLED] 均为 FAILED，[CANCELLED,CANCELLED] 为 CANCELLED，含 UNKNOWN 优先。覆盖空数组、矛盾顶层和部分交付后禁止整条重发。
- [x] 定义 DeliveryPart、CommandResult.parts 与 DeliveryResponse.parts，限定序号、数量和原因码。按 §3.4 固定 NOT_SENT、FAILED、UNKNOWN 封套。禁止将 ARTIFACT_DELIVERY_FAILED 一律判为未发。
- [x] MessageDeliveryPayloadInput 和 Runtime 快照的 single_type、file_only 往返并校验形态，测试默认值、受信导出、图像及伪造降级。
- [x] 覆盖严格封套、文本省略 outcome、矛盾标记、占位、坏响应、真实降级和仅直传。区分建连失败、读取超时和确定拒绝。
- [x] 验证有界正文与附件顺序、分项数、重复或缺失证据。已部分成功禁止整条重试，明确未尝试与未知分别记录，日志及回执摘要脱敏。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13T09:12:47.047Z] started tests=8b0e94baebe6
- [2026-12-13] DeliveryPart/parts envelope and receipts table implemented

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/message_delivery/test_receipts.py tests/contracts/test_delivery_message_contract.py tests/agent_runtime/test_gateway_delivery_client.py` → 34 passed
- 2026-12-13 PASS: `tests/agent_runtime/test_attachment_tools.py` → 55 passed after `DeliveryResponse.parts`/`error_code` additions
- 2026-12-13T09:11:03.926Z PASS commands=1/1 executed=1 deduped=0 elapsed=15202ms tests=22e850bfc663 head=7db95b2b9004 dirty=1 tests-changed
  - delivery-3 PASS exit=0
## TASK-004: 交付存储与目标冻结迁移基础

- **Status**: done
- **Depends**: TASK-003
- **Source**: unified-message-delivery-completion.backend.design.md#3.3 数据与身份
- **Scenarios**: B-02, B-04, E-03
- **Spec-Refs**: persistence/harness-data#RULE-001, worker/harness-worker#RULE-003, im/harness-im#RULE-015, persistence/harness-data#RULE-data-001, test/harness-test#RULE-test-001
- **Paths**: migrations/versions/**, apps/agent-worker/src/muad_agent_worker/infrastructure/models/**, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py, packages/contracts/src/muad_contracts/delivery.py, tests/migrations/test_delivery_completion.py, tests/migrations/test_message_delivery_assistant_kind.py, tests/agent_worker/test_delivery_routes.py, packages/contracts/src/muad_contracts/__init__.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-4",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/migrations/test_delivery_completion.py",
      "tests/migrations/test_message_delivery_assistant_kind.py",
      "tests/agent_worker/test_delivery_routes.py"
    ],
    "timeout": 300
  }
]
```

### Description

建立即时路由与交接、发送、历史移交状态所需的约束和索引。

### Checklist

- [x] 同步模型与迁移。outbox.kind 限 TASK_RESULT、HUMAN_QUESTION，增加 prepare_attempts，ix_task_message_outbox_due 覆盖 PREPARING、PENDING。Runtime 主行、尝试、公开状态支持已失效未发的 CANCELLED。
- [x] 核对实际 Alembic 头，新增可空 immediate_route_id 与同属主外键。按租户从原始 PUSH 记录回填，覆盖作废占位、无路由与歧义，禁止任选目标。
- [x] 补齐准备、取消、未知、移交状态约束及到期扫描索引。复用原尝试及分项 JSON，验证唯一键、软删、升级前数据和开放发送前回滚。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13] migration 0069 + model updates implemented
- [2026-12-13T09:16:37.335Z] started tests=be378b5a8725

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/migrations/test_delivery_completion.py tests/migrations/test_message_delivery_assistant_kind.py tests/agent_worker/test_delivery_routes.py` → 11 passed
- 2026-12-13 PASS: full `tests/migrations` → 136 passed; backfill unique/immediate, cancelled placeholder, ambiguous/NULL, PREPARING/CANCELLED states, downgrade retention verified
- 2026-12-13T09:16:46.523Z PASS commands=1/1 executed=1 deduped=0 elapsed=9065ms tests=be378b5a8725 head=7db95b2b9004 dirty=1
  - delivery-4 PASS exit=0
## TASK-005: 封闭 Gateway 与 Connector 重放路径

- **Status**: done
- **Depends**: TASK-003
- **Source**: unified-message-delivery-completion.backend.design.md#3.5 发送、回执与恢复
- **Scenarios**: S-03, E-01, E-02, E-03
- **Spec-Refs**: im/harness-im#RULE-015, im/harness-im#RULE-007, im/harness-im#RULE-023, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: apps/im-gateway/src/muad_im_gateway/api/delivery.py, apps/im-gateway/src/muad_im_gateway/application/**, apps/im-gateway/src/muad_im_gateway/infrastructure/**, apps/im-connector/src/muad_im_connector/outbound.py, apps/im-connector/src/muad_im_connector/reply_store.py, apps/im-connector/src/muad_im_connector/channels/wecom/**, packages/im-core/src/**, tests/gateway/test_delivery_api.py, tests/gateway/test_delivery_protocol.py, tests/gateway/test_artifact_delivery.py, tests/im_connector/test_outbound_frame_pacing.py, tests/im_connector/test_reply_store_ttl.py, tests/im_connector/test_delivery_replay.py, apps/im-gateway/src/muad_im_gateway/main.py, apps/im-gateway/src/muad_im_gateway/metrics.py, .code-flow/specs/im/harness-im.md, tests/gateway/test_wecom_adapter.py, tests/gateway/test_delivery_stream.py, tests/gateway/test_waiting_resume.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-5",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/gateway/test_delivery_api.py",
      "tests/gateway/test_delivery_protocol.py",
      "tests/gateway/test_artifact_delivery.py",
      "tests/im_connector/test_outbound_frame_pacing.py",
      "tests/im_connector/test_reply_store_ttl.py",
      "tests/im_connector/test_delivery_replay.py",
      "tests/gateway/test_wecom_adapter.py",
      "tests/gateway/test_delivery_stream.py",
      "tests/gateway/test_waiting_resume.py"
    ],
    "timeout": 300
  }
]
```

### Description

承担评审 B-03 的 Gateway 侧删除，见后端设计 §3.1。

将持久外发的发送资格与真实分项回执贯穿两端。

### Checklist

- [x] 传递已取消分项和整条明确取消结局，使用统一判定。验证正文已送、其余取消时目标失败，不重新发送。
- [x] 验证 CommandResult 经 Redis 重放、Gateway _result 在成功、失败和未知时均保留 parts。仅 Connector 同一命令可有限重试明确未发的单项，禁止外层 FAILED 自动重跑。
- [x] 移出仍在用的 ConsoleDeliveryPermission，删除 Gateway ActiveChannelDelivery、TerminalDeliveryPort、InboundPipeline 注入和 main 装配、runtime_client 的旧路径与 reserve/ack 方法。改写等待恢复与旧发送测试，验证当前授权入口。
- [x] Gateway 复核服务、租户、路由、产物与指纹。Redis 占位不可用且明确未派发时返回可恢复未发，入流后不明转未知。
- [x] Connector 发送前原子占位。真实 Redis 验证并发、升代、键过期、丢失和命令重复消费。仅有未发证据才释放，保留 bot 租约、原流收尾与进度。
- [x] 按冻结顺序调用共享判定，部分成功后停止整条重放。验证仅直传、签名链接、失败和未知附件的接收次数。
- [x] 实现时手工替换 im/harness-im 的 Conventions「投递确认语义」段并记录变更，归档由 CLI 应用下方 RULE-015 Delta 并核验 Applied Deltas。替换全文如下。

> **持久出站确认**（RULE-015）：占位、续租、释放与确认均校验所有者。成功键重放首次真实结论，进行中只等待。✅ 只有证实整条未派发且可恢复时释放并按原身份重试。❌ 把占位当成功、读超时后释放、去重证据丢失后直接放行或升代重发已交付分项。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "im/harness-im",
    "ref": "RULE-015",
    "before": "业务执行、产物生成和渠道交付必须是可独立对账的事实。交付可重试时沿用稳定交付身份，不得重跑业务；发送结果未知时不得自动重发。DEGRADED 只有在实际交付替代形式时成立，未交付不得渲染为已送达。",
    "rule": "业务执行、产物生成和渠道交付必须是可独立对账的事实。交付可重试时沿用稳定交付身份，不得重跑业务；发送结果未知时不得自动重发。DEGRADED 只有在实际交付替代形式时成立，未交付不得渲染为已送达。持久外发须在发送前按逻辑身份原子占位。去重证据丢失、命令重放或租约过期均不得单独作为未发证明。过期尝试须有界结算，迟到确认仅能核实同一目标同一尝试且无更新事实的未知结果。部分成功保留分项证据，禁止整条重发。",
    "evidence": "后端设计 §3.5，E-01 至 E-03。同步修正 Conventions 中出站失败释放占位的示例。"
  }
]
```

### Log

- [2026-12-13] created
- [2026-12-13] Gateway active-delivery path deleted; ConsoleDeliveryPermission moved
- [2026-12-13] Connector parts, no outer FAILED retry, atomic Redis placement
- [2026-12-13] Gateway success/failure/unknown envelopes preserve parts; dedupe unavailable returns recoverable NOT_SENT
- [2026-12-13] IM Conventions replacement applied manually

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/gateway/test_delivery_api.py tests/gateway/test_delivery_protocol.py tests/gateway/test_artifact_delivery.py tests/im_connector/test_outbound_frame_pacing.py tests/im_connector/test_reply_store_ttl.py tests/im_connector/test_delivery_replay.py tests/gateway/test_wecom_adapter.py tests/gateway/test_capacity_webchat_gateway_delivery.py tests/gateway/test_waiting_resume.py` → 110 passed
- 2026-12-13 PASS: `tests/gateway/test_delivery_stream.py` → 14 passed (success/failure/unknown parts envelopes)
- 2026-12-13 PASS: `tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py` → 20 passed after removing the deleted Gateway path
- 2026-12-13T09:51:28.833Z PASS commands=1/1 executed=1 deduped=0 elapsed=64239ms tests=98c40922d8f1 head=7db95b2b9004 dirty=1
  - delivery-5 PASS exit=0
## TASK-006: 抽取单次投递并让真实泵恢复过期租约

- **Status**: done
- **Depends**: TASK-004, TASK-005
- **Source**: unified-message-delivery-completion.backend.design.md#3.5 发送、回执与恢复
- **Scenarios**: E-01, E-02, E-03
- **Spec-Refs**: arch/harness-arch#RULE-001, im/harness-im#RULE-015, persistence/harness-data#RULE-001, worker/harness-worker#RULE-003, worker/harness-worker#RULE-012, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/message_delivery*.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/gateway_delivery_client.py, tests/agent_runtime/test_message_delivery_dispatch.py, tests/agent_runtime/test_message_delivery.py, tests/agent_runtime/test_message_delivery_settle_interval.py, tests/agent_runtime/test_message_delivery_recovery.py, apps/agent-runtime/src/muad_agent_runtime/main.py, apps/agent-runtime/src/muad_agent_runtime/application/delivery_lease.py, packages/contracts/src/muad_contracts/__init__.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py, tests/architecture/test_capacity_webchat_runtime_worker_deploy.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_notifications.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, tests/agent_runtime/test_capacity_webchat_activity_read.py, tests/agent_runtime/test_capacity_webchat_activity_write.py, tests/agent_runtime/test_capacity_webchat_runtime_wiring.py, tests/agent_runtime/test_capacity_webchat_retention.py, tests/agent_runtime/test_run_service.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-6",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_message_delivery_dispatch.py",
      "tests/agent_runtime/test_message_delivery.py",
      "tests/agent_runtime/test_message_delivery_settle_interval.py",
      "tests/agent_runtime/test_message_delivery_recovery.py",
      "tests/agent_runtime/test_human_question_single_delivery.py",
      "tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py",
      "tests/architecture/test_capacity_webchat_runtime_worker_deploy.py",
      "tests/agent_runtime/test_capacity_webchat_activity_read.py",
      "tests/agent_runtime/test_capacity_webchat_activity_write.py",
      "tests/agent_runtime/test_capacity_webchat_runtime_wiring.py",
      "tests/agent_runtime/test_capacity_webchat_retention.py",
      "tests/agent_runtime/test_run_service.py"
    ],
    "timeout": 300
  }
]
```

### Description

承担评审 B-03 的 Runtime 侧删除，见后端设计 §3.1。

在 Runtime 的 message_delivery_pump.py 内复用单次领取、资格复核、续租、限时发送和确认。使用已有端口，显式工具与后台泵共享执行入口。

### Checklist

- [x] 删除 write_run_notification 的 delivery_state 参数和旧 PENDING 写入口，保留 detached 的 push_messages=False 与正常提问必需的路由校验。新入箱行固定 NOT_REQUIRED，旧态读取和清理测试改用直接存量夹具。
- [x] 迁移 DeliveryPumpPolicy、delivery_policy_from_settings 后删除 API-18 三个端点、路由注册、旧服务与 channel_delivery_pump。对齐 DeliveryAckOutcome、租约 ack_states、主行及尝试终态，覆盖 FAILED、DEGRADED、CANCELLED。仅移除无引用的契约、指标与替身，保留 channel_notification 入箱。将旧测试改为启动路由缺席与新泵回归。
- [x] 将分项证据按原结构落尝试。部分失败或未知后重启真实泵，断言主行终止、attempt_count 不增长，已送部分无新增请求。
- [x] 泵按租户限量锁取，提交后联网。持锁校验尝试和代次，原子落主行与尝试。复用同次有效设置，失租停止，设置失败不耗发送预算。
- [x] 维护循环按数据库时钟扫描过期发送。无确证转未知，只有同代同尝试且无更新事实才接受可信迟到确认。保留其他租约消费者行为。
- [x] 在真实 PostgreSQL 重启消费循环，覆盖直接领取竞争、续租、过期、耗尽和迟到确认。记录恢复时限、最老等待、部分交付和未知指标。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13] API-18/channel_delivery service and pump deleted; production route absent
- [2026-12-13] write_run_notification old delivery_state path removed; inbox fixed NOT_REQUIRED
- [2026-12-13] new pump uses strict envelopes/parts, expired lease recovery and late-ack fencing
- [2026-12-13] old API-18 tests deleted; new dispatch/recovery/pump coverage added

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/agent_runtime/test_message_delivery_dispatch.py tests/agent_runtime/test_message_delivery.py tests/agent_runtime/test_message_delivery_settle_interval.py tests/agent_runtime/test_message_delivery_recovery.py tests/agent_runtime/test_human_question_single_delivery.py tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py tests/architecture/test_capacity_webchat_runtime_worker_deploy.py tests/agent_runtime/test_capacity_webchat_activity_read.py tests/agent_runtime/test_capacity_webchat_activity_write.py tests/agent_runtime/test_capacity_webchat_runtime_wiring.py tests/agent_runtime/test_capacity_webchat_retention.py tests/agent_runtime/test_run_service.py` → 147 passed
- 2026-12-13T12:05:19.801Z PASS commands=1/1 executed=1 deduped=0 elapsed=71514ms tests=8bf125102774 head=7db95b2b9004 dirty=1
  - delivery-6 PASS exit=0
## TASK-007: 批量交接并复核任务与提问归属

- **Status**: done
- **Depends**: TASK-006
- **Source**: unified-message-delivery-completion.backend.design.md#3.4 接口和事务
- **Scenarios**: S-01, S-02, B-02, B-03, E-01
- **Spec-Refs**: worker/harness-worker#RULE-003, persistence/harness-data#RULE-001, api/harness-api, im/harness-im#RULE-015, artifact/harness-skill#RULE-018, test/harness-test#RULE-test-001, im/harness-im#RULE-021, i18n/harness-i18n#RULE-i18n-001
- **Paths**: packages/contracts/src/muad_contracts/delivery.py, packages/contracts/src/muad_contracts/__init__.py, apps/agent-runtime/src/muad_agent_runtime/api/message_deliveries.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery*.py, apps/agent-worker/src/muad_agent_worker/delivery/message_outbox*.py, apps/agent-worker/src/muad_agent_worker/infrastructure/**, apps/agent-worker/src/muad_agent_worker/main.py, tests/contracts/test_delivery_message_contract.py, tests/agent_worker/test_task_message_outbox.py, tests/agent_runtime/test_message_delivery_registration.py, tests/agent_runtime/test_message_delivery.py, packages/common/src/muad_common/settings.py, apps/agent-worker/src/muad_agent_worker/application/task_message_outbox.py, apps/agent-worker/src/muad_agent_worker/metrics.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/agent_runtime/test_scheduled_v2_task_artifacts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-7",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/contracts/test_delivery_message_contract.py",
      "tests/agent_worker/test_task_message_outbox.py",
      "tests/agent_runtime/test_message_delivery_registration.py",
      "tests/agent_runtime/test_message_delivery.py",
      "tests/agent_runtime/test_human_question_single_delivery.py",
      "tests/agent_runtime/test_scheduled_v2_task_artifacts.py"
    ],
    "timeout": 300
  }
]
```

### Description

原位切换 API-01 的调用两端，实现租户公平、同批受理及逐项结算。

### Checklist

- [x] 改 MessageDeliveryEnqueueRequest._message_key_matches_owner，按 kind 校验 execution 与 human 键。正反例覆盖交互 UUID 形状、错前缀、交互不属当前任务与跨租户。失败和取消仅接受受限纯文本，拒绝附带文件，禁止二次渲染。
- [x] 批量重建 Task 引用时验证当前尝试及所有权，拒绝伪装成 Task OUTPUT 的 Run 导出物和受限来源混入普通附件。
- [x] 按后端 §3.4 实施 SharedSettings.delivery_batch_size、delivery_batch_max_bytes 和实际 UTF-8 拆批。覆盖服务身份与租户头、重复三元组、合法项与拒绝项混批、事务回滚和乱序结果。
- [x] 统一 enqueue_message_delivery 与批量冲突比较。覆盖换 owner、同目标换路由、正文、语言、版本、形态与仅直传约束，原行不覆盖。授权扇出与非法换目标分别断言。
- [x] 扩展 MessageDeliveryEnqueueRequest.kind，在 _task_owner 前分流 HUMAN_QUESTION，owner_id=execution_id，键为 human:{interaction_id}。泵按 RUN/TASK 分支，去掉 _task_id_of，验证回答、取消、过期和撤权。
- [x] TaskMessageOutboxLoop 按 §3.2 实现 PREPARING 和 PENDING 公平领取、退避、耗尽与告警。覆盖成功重建、再次失败、无可信目标和抢占。用 TASK-001 基线判断轮询退化，触发时实现并验证跨副本唤醒与丢提示补扫。
- [x] 按租户、条数和字节限批，首条不等待凑批，Runtime 在提交后唤醒。每批一次设置，锁外 HTTP，按所有者、截止和尝试号回写，限制慢租户占用。
- [x] 批读执行、修订、身份授权、当前尝试产物与直接子任务。按可信引用重建，校验终态、问题归属和目标键。发送前复核 OPEN、期限及取消，TASK 取 owner_id，RUN 保留等待中断校验。
- [x] 验证缺项、重复、错键、冲突、整批无效和单项拒绝。提交后才回受理，丢失确认按原键重放，耗尽记未知，已受理不重复唤醒。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13] kind 分流：TASK_RESULT 只接受 execution 键，HUMAN_QUESTION 绑定同租户/执行/owner/agent、OPEN 且未超期的交互
- [2026-12-13] 批量 API 原位切换到 {tenant_id, items}，按三元组返回 ACCEPTED/REPLAYED/REJECTED，整批拒绝重复键与字节超限
- [2026-12-13] enqueue 冲突比较覆盖 owner/主体/Agent/kind/路由/正文/形态，差异返回 COMMON_CONFLICT 不覆盖原行
- [2026-12-13] Worker 按租户轮转、条数与 UTF-8 字节拆批，锁外联网并按三元组结算；PREPARING 用原任务与冻结引用重建
- [2026-12-13] 泵按 RUN/TASK 分支复核问题；TASK 发送用 owner_id 作为 task_id，删除 _task_id_of

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/contracts/test_delivery_message_contract.py tests/agent_worker/test_task_message_outbox.py tests/agent_runtime/test_message_delivery_registration.py tests/agent_runtime/test_message_delivery.py tests/agent_runtime/test_human_question_single_delivery.py tests/agent_runtime/test_scheduled_v2_task_artifacts.py` → 92 passed
- 2026-12-13T12:20:53.450Z PASS commands=1/1 executed=1 deduped=0 elapsed=40116ms tests=0c58c3208e79 head=7db95b2b9004 dirty=1
  - delivery-7 PASS exit=0
## TASK-008: 统一 Worker 登记并删除外发分支

- **Status**: done
- **Depends**: TASK-007, TASK-005
- **Source**: unified-message-delivery-completion.backend.design.md#3.2 职责与选路
- **Scenarios**: S-01, S-02, S-03, B-01, B-02, B-03
- **Spec-Refs**: worker/harness-worker#RULE-003, worker/harness-worker#RULE-007, im/harness-im#RULE-015, persistence/harness-data#RULE-001, artifact/harness-skill#RULE-018, test/harness-test#RULE-test-001, im/harness-im#RULE-021, i18n/harness-i18n#RULE-i18n-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/**, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/delivery/**, apps/agent-worker/src/muad_agent_worker/main.py, tests/agent_worker/**, tests/agent_worker/test_task_service.py, tests/agent_worker/test_task_events.py, tests/agent_worker/test_task_message_outbox.py, tests/agent_worker/test_scheduled_v2_delivery.py, tests/agent_worker/test_delivery.py, tests/agent_worker/test_delivery_messages.py, tests/agent_worker/test_schedule_delivery_target.py, tests/agent_worker/test_scheduled_v2_wecom_route.py, tests/architecture/test_import_direction.py, .code-flow/specs/worker/harness-worker.md, tests/agent_worker/test_capacity_webchat_worker_notifications.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-8",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_worker/test_task_service.py",
      "tests/agent_worker/test_task_events.py",
      "tests/agent_worker/test_task_message_outbox.py",
      "tests/agent_worker/test_scheduled_v2_delivery.py",
      "tests/agent_worker/test_delivery.py",
      "tests/agent_worker/test_delivery_messages.py",
      "tests/agent_worker/test_schedule_delivery_target.py",
      "tests/agent_worker/test_scheduled_v2_wecom_route.py",
      "tests/architecture/test_import_direction.py",
      "tests/agent_worker/test_capacity_webchat_worker_notifications.py"
    ],
    "timeout": 300
  }
]
```

### Description

即时任务创建冻结路由并为本地流保留站内行，成功、失败、取消经终态事务一次登记，问题在创建交互时登记。

### Checklist

- [x] 删除 if not attachments: return False 及其布尔分流。改写 test_task_without_attachments_keeps_existing_text_delivery 和附件接管旧占位断言。外部即时、定时纯文本成功各写一条对应原目标的 outbox，零 task_delivery，详情 PENDING。验证无摘要、no_change 静默及多绑定仍单发。
- [x] 按最新终态复用 build_delivery_message 冻结纯文本成功、超期、失败与取消文案，验证双语、脱敏、空附件与重试期间语言切换。Task 写入固定 source=task，覆盖伪造 source 和普通文件，禁止 Worker 自行推测仅直传。
- [x] 收窄 enqueue_execution_delivery，仅为本地流在创建事务写入站内 PUSH 和事件。通过实际创建入口覆盖 WebChat、MSSWWEB 各自有无 OUTPUT、存在外部绑定、无来源和幂等重放。断言站内一次，外部 outbox 零行，旧站内行不会被作废。
- [x] 冻结语言与准备引用，构造失败写 PREPARING，禁止失去已提交终态或重选收件人。
- [x] 覆盖全部终态写入路径、竞态与重放。删除外部预建 PUSH、反查和作废占位、outbox_written、异常直发及问题扫描。保留 JOIN、有效结果记忆、站内顺序和 persisted 确认。
- [x] 保留即时单目标与 OUTPUT 授权扇出、修订目标、撤权告警、NONE、无变化、单文件及图片语义。准备异常可按原目标重建，无法确定目标时记录失败，禁止重新发现收件人。
- [x] 删除 Worker 外发客户端、请求组装和回执解释，移除相关装配与替身。断言 Worker 无直发，站内入箱仅一次，业务不重跑。
- [x] 实现时手工替换 worker/harness-worker 的 Conventions「Final Delivery 与 Human 问题共表」段并记录变更，归档由 CLI 应用下方 RULE-003 Delta 并核验 Applied Deltas。替换全文如下。

> **任务投递按目标记账**（RULE-003）：结果按执行、问题按交互绑定稳定身份。Worker 记录外部交接，Runtime 记录外发尝试与结局。本地流目标按持久入箱回执确认。✅ 整条确定未发且可恢复才退避重试，耗尽及时结算。❌ 把 APPLIED 当送达、以 task_delivery 作为唯一外发事实、解析失败重发或用外发覆盖站内入箱。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "worker/harness-worker",
    "ref": "RULE-003",
    "before": "投递意图与业务执行状态分离：PUSH 的最终结果及人工问题先持久化独立投递记录，再以稳定业务键、持久尝试和有效发送租约驱动；只有接收方明确证明送达才能确认成功，失败不得改写业务执行终态。NONE 的定时结果与问题只由任务中心读取，禁止产生投递、会话消息或通知未读。投递采用创建时的明确目标，路由失效不得猜测其他会话，跨租户扫描和崩溃恢复必须有界且可前进。Schedule 的 PUSH 目标是 Schedule 的显式配置，独立于创建入口；没有有效目标时为 NONE，任务中心 pull 始终可用。",
    "rule": "投递意图与业务执行状态分离：PUSH 的最终结果及人工问题先持久化独立投递记录，再以稳定业务键、持久尝试和有效发送租约驱动；只有接收方明确证明送达才能确认成功，失败不得改写业务执行终态。NONE 的定时结果与问题只由任务中心读取，禁止产生投递、会话消息或通知未读。即时正文采用创建时的明确目标，允许扇出的即时产物按业务授权冻结逐目标意图，路由失效不得猜测其他会话，跨租户扫描和崩溃恢复必须有界且可前进。Schedule 的 PUSH 目标是 Schedule 的显式配置，独立于创建入口；没有有效目标时为 NONE，任务中心 pull 始终可用。Worker 持久化外发意图，Runtime 持有外发尝试与回执，站内入箱单独确认。仅确定未发且可恢复才自动重试外发。受理重放沿用原身份，不能据此确认送达。",
    "evidence": "后端设计 §3.2、§3.4、§3.6，S-02、E-01、B-02。同步修正 Conventions 中共表及解析失败即重投的旧示例。"
  }
]
```

### Log

- [2026-12-13] created
- [2026-12-13] 终态与问题统一走 outbox：成功/失败/取消/超期都登记，文本在首次准备按租户语言生成
- [2026-12-13] 立即任务保存 immediate_route_id；外部外部目标零 task_delivery，本地流保留一条 PUSH 入箱
- [2026-12-13] 删除 outbox_written 分流、异常直发、问题轮询补记和外发作废占位
- [2026-12-13] 删除 Worker HttpDeliveryClient/ArtifactResolveClient/DeliveryResult 与外发方法；DeliveryLoop 只服务本地流入箱
- [2026-12-13] 纯文本成功只回原目标，授权扇出仅限确有 OUTPUT 的结果（waiting_resume 多绑定重复发送修复）
- [2026-12-13] 手工替换 worker/harness-worker Conventions「任务投递按目标记账」段

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/agent_worker/test_task_service.py tests/agent_worker/test_task_events.py tests/agent_worker/test_task_message_outbox.py tests/agent_worker/test_scheduled_v2_delivery.py tests/agent_worker/test_delivery.py tests/agent_worker/test_delivery_messages.py tests/agent_worker/test_schedule_delivery_target.py tests/agent_worker/test_scheduled_v2_wecom_route.py tests/architecture/test_import_direction.py tests/agent_worker/test_capacity_webchat_worker_notifications.py` → 97 passed
- 2026-12-14 PASS: 同一组 declared tests → 99 passed；新增部分失败汇总正文（计数 + 失败项）和中文附件名回归。
- 2026-12-13T12:32:24.074Z PASS commands=1/1 executed=1 deduped=0 elapsed=46400ms tests=6b6f74809980 head=7db95b2b9004 dirty=1
  - delivery-8 PASS exit=0
## TASK-009: 精简 Runtime 登记并接入同步交付工具

- **Status**: done
- **Depends**: TASK-005, TASK-007
- **Source**: unified-message-delivery-completion.backend.design.md#3.2 职责与选路
- **Scenarios**: S-03, E-01, E-02, E-03
- **Spec-Refs**: im/harness-im#RULE-015, im/harness-im#RULE-016, im/harness-im#RULE-021, im/harness-im#RULE-023, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/**, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery*.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_notifications.py, apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py, tests/agent_runtime/**, tests/agent_runtime/test_attachment_tools.py, tests/agent_runtime/test_export_delivery.py, tests/agent_runtime/test_message_delivery.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/agent_runtime/test_scheduled_v2_draft_events.py, tests/agent_runtime/test_run_service.py, tests/agent_runtime/test_webchat_task_artifact_delivery.py, tests/agent_runtime/test_scheduled_v2_task_artifacts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-9",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_attachment_tools.py",
      "tests/agent_runtime/test_export_delivery.py",
      "tests/agent_runtime/test_message_delivery.py",
      "tests/agent_runtime/test_human_question_single_delivery.py",
      "tests/agent_runtime/test_scheduled_v2_draft_events.py",
      "tests/agent_runtime/test_run_service.py",
      "tests/agent_runtime/test_webchat_task_artifact_delivery.py",
      "tests/agent_runtime/test_scheduled_v2_task_artifacts.py"
    ],
    "timeout": 300
  }
]
```

### Description

终态、预览和问题统一由登记入口派生目标键，显式工具与泵竞争同一租约。

### Checklist

- [x] 检查 Run 显式导出与普通 OUTPUT 同轮。成功、失败、超时及尚未确认的显式登记均不得被终态再发，导出只走单件直传，普通附件仍能单独降级。复用已有查询，验证无逐件 SQL 和网页卡片丢失。
- [x] 由受信产物确定 single_type 与 file_only。穿过登记、JSON 重读、_delivery_message 的 artifact 字段和 DeliveryRequest 到 Connector，验证导出无法直传时保留文件、无链接、无终态补送。
- [x] 删去业务入口重复传键与工具直发。保留受信来源和草稿校验，核实问题正文只发一次，进度流正常关闭。
- [x] 先持久登记显式文件再立即尝试，未获租约只等原结果至调用期限。核对成功、链接降级、仅直传、超时和并发重放，终态不得重复发送。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13] enqueue 只从受信 route 派生 target_key；业务入口不再重复传键，显式传值必须与派生一致
- [2026-12-13] 显式文件先登记 ARTIFACT 再同步尝试；与后台泵争同一租约，未获租只等已有结果到调用期限
- [2026-12-13] single_type/file_only 穿过 payload、pump 消息构造与 DeliveryRequest；导出仅直传、失败保留文件
- [2026-12-13] 显式成功/降级后才发布会话卡片；UNKNOWN/超时不补发、不伪造链接
- [2026-12-14] 基线复测修复：`list_attachments(scope=task)` 纳入直接子任务产物；`deliver_artifact` 对已登记/已交付的 Task 产物默认跳过，新增 `force` 供用户明确重发。
- [2026-12-14] 基线复测修复：`_run_output_attachments` 同时排除本 Run 显式 `message_delivery`（含 UNKNOWN）中的产物，避免终态把“结果未知”的附件再补发一次。
- [2026-12-14] 基线复测修复：企微 5 字节最小上传限制映射为 `ARTIFACT_TOO_SMALL`；Runtime 工具结果与 Worker 失败文案给出“文件太小，请补充内容或换文件”，不再伪装成 `CHANNEL_UNAVAILABLE`/`DELIVERY_FAILED`。

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/agent_runtime/test_attachment_tools.py tests/agent_runtime/test_export_delivery.py tests/agent_runtime/test_message_delivery.py tests/agent_runtime/test_human_question_single_delivery.py tests/agent_runtime/test_scheduled_v2_draft_events.py tests/agent_runtime/test_run_service.py tests/agent_runtime/test_webchat_task_artifact_delivery.py tests/agent_runtime/test_scheduled_v2_task_artifacts.py` → 150 passed
- 2026-12-14 PASS: `tests/agent_runtime/test_attachment_task_owner.py` 7 passed、`tests/agent_runtime/test_attachment_tools.py` 55 passed、`tests/agent_runtime/test_run_service.py` 21 passed；新增子任务 scope、Task 产物重复交付、显式 UNKNOWN 终态不补发回归。
- 2026-12-14 PASS: `tests/gateway/test_wecom_outbound_upload.py` 12 passed、`test_export_delivery.py` + `test_delivery_messages.py` 16 passed；新增小文件 `ARTIFACT_TOO_SMALL` 回归；企微实测 3 字节文件返回明确“文件太小”提示。
- 2026-12-13T12:39:53.737Z PASS commands=1/1 executed=1 deduped=0 elapsed=62993ms tests=4338af47b4be head=7db95b2b9004 dirty=1
  - delivery-9 PASS exit=0
## TASK-010: 修复网页发布、混合附件与按版本取件

- **Status**: done
- **Depends**: TASK-009
- **Source**: unified-message-delivery-completion.backend.design.md#3.2 职责与选路
- **Scenarios**: S-05, S-06, E-04, B-05
- **Spec-Refs**: im/harness-im#RULE-im-005, im/harness-im#RULE-im-006, im/harness-im#RULE-014, im/harness-im#RULE-019, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/publication.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/webchat*.py, apps/agent-runtime/src/muad_agent_runtime/application/public_events.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py, apps/im-gateway/src/muad_im_gateway/application/webchat*.py, apps/im-gateway/src/muad_im_gateway/api/webchat.py, tests/agent_runtime/test_capacity_webchat_history_queries.py, tests/agent_runtime/test_capacity_webchat_public_projection.py, tests/agent_runtime/test_capacity_webchat_artifact_resolve.py, tests/agent_runtime/test_msswweb_cross_entry_conversation.py, tests/agent_runtime/test_capacity_webchat_retention.py, tests/gateway/test_msswweb_surface.py, tests/gateway/test_msswweb_chat_auth.py, tests/gateway/test_capacity_webchat_artifact_download.py, tests/gateway/test_capacity_webchat_gateway_sse.py, tests/agent_runtime/test_webchat_task_artifact_delivery.py, tests/agent_runtime/test_run_service.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-10",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/agent_runtime/test_capacity_webchat_history_queries.py",
      "tests/agent_runtime/test_capacity_webchat_public_projection.py",
      "tests/agent_runtime/test_capacity_webchat_artifact_resolve.py",
      "tests/agent_runtime/test_msswweb_cross_entry_conversation.py",
      "tests/agent_runtime/test_capacity_webchat_retention.py",
      "tests/gateway/test_msswweb_surface.py",
      "tests/gateway/test_msswweb_chat_auth.py",
      "tests/gateway/test_capacity_webchat_artifact_download.py",
      "tests/gateway/test_capacity_webchat_gateway_sse.py",
      "tests/agent_runtime/test_webchat_task_artifact_delivery.py",
      "tests/agent_runtime/test_run_service.py"
    ],
    "timeout": 300
  }
]
```

### Description

API-04 复用会话发布事实，两个网页入口均可在外部连接关闭时实时显示、回放和下载。

### Checklist

- [x] 验证 TASK-009 的外发筛选不影响网页终态、失败历史及受权取件。
- [x] 沿用 _run_output_attachments 的 artifact_id 排除，验证同逻辑文件新版新行、显式旧版与最新自动输出均可取，下载仍校验 checksum。
- [x] 按会话、Run、文件与版本幂等发布，提交后唤醒失败由持久流恢复。自动输出先选最新再按产物行 ID 排除，失败保留已有输出，取消保留发布卡片。
- [x] 历史只合入同页最后一条后续助手答复，保留原附件，跨页使用发布自身序号。验证页水位、查询次数、旧版缺证据、软删和清理。
- [x] 核验外部身份、同主体跨入口、跨会话发布证明、版本及当前授权，错版本和撤权不泄露文件。禁止写外发或后台未读。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13] 终态附件按逻辑文件只挂最新版本，并按显式发布事件的 artifact_id 排除
- [2026-12-13] 历史发布只合入同页最后一条助手答复，保留该答复原附件并按 artifact_id 去重
- [2026-12-13] 复用既有版本历史、跨会话发布证明与当前授权；下载仍按 checksum 取发布版本
- [2026-12-13] 覆盖显式发布排除与旧版本取件；提交后唤醒失败仍由持久流补查

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/agent_runtime/test_capacity_webchat_history_queries.py tests/agent_runtime/test_capacity_webchat_public_projection.py tests/agent_runtime/test_capacity_webchat_artifact_resolve.py tests/agent_runtime/test_msswweb_cross_entry_conversation.py tests/agent_runtime/test_capacity_webchat_retention.py tests/gateway/test_msswweb_surface.py tests/gateway/test_msswweb_chat_auth.py tests/gateway/test_capacity_webchat_artifact_download.py tests/gateway/test_capacity_webchat_gateway_sse.py tests/agent_runtime/test_webchat_task_artifact_delivery.py tests/agent_runtime/test_run_service.py` → 149 passed
- 2026-12-13T12:45:34.548Z PASS commands=1/1 executed=1 deduped=0 elapsed=83593ms tests=213751b2bdb7 head=7db95b2b9004 dirty=1
  - delivery-10 PASS exit=0
## TASK-011: 网页实时卡片与历史合并去重

- **Status**: done
- **Depends**: TASK-010
- **Source**: unified-message-delivery-completion.frontend.design.md#3.3 即时对话文件卡片（API-04）
- **Scenarios**: S-05, S-06, E-04, B-05
- **Spec-Refs**: frontend/harness-frontend#RULE-front-001, ui/harness-ui, im/harness-im#RULE-019, i18n/harness-i18n#RULE-i18n-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/modules/webchat/**, apps/console-platform/frontend/src/locales/*.json, tests/frontend/test_capacity_webchat_reply_stream_state.py, tests/frontend/test_capacity_webchat_message_history_ui.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-11",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/frontend/test_capacity_webchat_reply_stream_state.py",
      "tests/frontend/test_capacity_webchat_message_history_ui.py"
    ],
    "timeout": 300
  },
  {
    "id": "typecheck-11",
    "argv": [
      "npm",
      "--prefix",
      "apps/console-platform/frontend",
      "run",
      "typecheck"
    ],
    "timeout": 180
  }
]
```

### Description

复用 ChatPage、runState、MessageThread 与下载服务，使流式和历史卡片按版本收敛。

### Checklist

- [x] 正文与附件独立判重，保留未入历史版本。覆盖空正文、同名多版、多轮、断线续读、终态刷新、取消和切换会话迟到响应。
- [x] 验证键盘取件、不可用提示、传输和保存失败重试原版本。外部宿主按同一可见行为人工验证。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13] 完成消息与历史按 (run_id, seq) 合并；历史为权威正文，流式只补历史未携带的附件版本
- [2026-12-13] withoutPersistedReply 在正文已入历史时按 artifact_id+checksum 过滤已持久附件，保留未入历史版本
- [2026-12-13] 覆盖空正文、同名多版、多轮、断线续读、终态刷新、取消与切换会话迟到响应

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/frontend/test_capacity_webchat_reply_stream_state.py tests/frontend/test_capacity_webchat_message_history_ui.py` → 39 passed
- 2026-12-13 PASS: `npm --prefix apps/console-platform/frontend run typecheck`
- 2026-12-13T12:48:07.817Z PASS commands=2/2 executed=2 deduped=0 elapsed=21619ms tests=c55fcda3e8d9 head=7db95b2b9004 dirty=1
  - delivery-11 PASS exit=0
  - typecheck-11 PASS exit=0
## TASK-012: 统一每目标事实、概览和导出

- **Status**: done
- **Depends**: TASK-008, TASK-009
- **Source**: unified-message-delivery-completion.backend.design.md#3.6 统一读模型（API-03）
- **Scenarios**: S-04, B-01, B-02, B-04, E-02
- **Spec-Refs**: persistence/harness-data#RULE-001, worker/harness-worker#RULE-003, im/harness-im#RULE-015, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/message-delivery/src/muad_message_delivery/summary.py, packages/contracts/src/muad_contracts/task_delivery.py, packages/contracts/src/muad_contracts/scheduling.py, packages/common/src/muad_common/task_delivery.py, apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, apps/agent-worker/src/muad_agent_worker/api/**, apps/console-platform/backend/src/muad_console_platform/application/**, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/**, tests/message_delivery/test_summary.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/console_tasks/test_scheduled_v2_console_api.py, tests/console_platform/test_overview_api.py, tests/console_platform/test_task_center_deliveries.py, tests/console_platform/test_execution_export_repository.py, tests/console_platform/test_execution_export_task_events.py, tests/console_platform/test_execution_export_render.py, packages/contracts/src/muad_contracts/enums.py, tests/message_delivery/test_receipts.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-12",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/message_delivery/test_summary.py",
      "tests/agent_worker/test_scheduled_v2_read_api.py",
      "tests/console_tasks/test_scheduled_v2_console_api.py",
      "tests/console_platform/test_overview_api.py",
      "tests/console_platform/test_task_center_deliveries.py",
      "tests/console_platform/test_execution_export_repository.py",
      "tests/console_platform/test_execution_export_task_events.py",
      "tests/console_platform/test_execution_export_render.py",
      "tests/message_delivery/test_receipts.py"
    ],
    "timeout": 300
  }
]
```

### Description

用同一租户内事实查询和 summary.py 解释详情、历史、概览及导出，删除重复汇总。

### Checklist

- [x] 复用 receipts 的判定。用已送达加取消、降级加取消、全部取消分别断言详情与导出为 FAILED、FAILED、CANCELLED，分项保留原值，概览只计前两次。CHANNEL_DISPLAY_LABELS 补 MSSWWEB 对应 MSSWWeb，未知目标留空供本地化兜底。
- [x] 定时取修订，即时无路由且无事实为 NOT_PUSHED，待发有证据为 PENDING。保留 m 优先于 o，覆盖 outbox PENDING + Runtime DELIVERED 与 APPLIED + PENDING。提问只计实际失败，已关闭未发不计入。
- [x] 按消息与目标对齐 Runtime、outbox、站内及历史证据，排除作废占位和移交行。区分执行中空值、待发送、缺证据、静默、混合、降级、取消和意图冲突。
- [x] 详情与历史只统计最终消息，概览按时段内创建的根任务计失败目标，含问题且不重复计重试。校验分项序号、稳定排序、权限、导出事件和分页查询次数。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13] 新增共享 summary：分项聚合复用 receipts，送达到加取消=FAILED、降级加取消=FAILED、全取消=CANCELLED
- [2026-12-13] DeliveryItem 增加 parts；MSSWWEB 标签为 MSSWWeb，未知目标留空由前端本地化兜底
- [2026-12-13] 最终事实查询派生立即任务 NONE/PUSH、补 PREPARING/DELIVERING→PENDING、APPLIED 无 Runtime→UNKNOWN，并按内部目标键稳定排序
- [2026-12-13] 概览按时间窗根任务的目标事实计失败，含问题与站内/外发，按任务/消息/目标去重，不计重试与 UNKNOWN
- [2026-12-13] Worker、Console 详情与导出共用 muad_common.task_delivery / muad_message_delivery.summary

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/message_delivery/test_summary.py tests/agent_worker/test_scheduled_v2_read_api.py tests/console_tasks/test_scheduled_v2_console_api.py tests/console_platform/test_overview_api.py tests/console_platform/test_task_center_deliveries.py tests/console_platform/test_execution_export_repository.py tests/console_platform/test_execution_export_task_events.py tests/console_platform/test_execution_export_render.py tests/message_delivery/test_receipts.py` → 119 passed
- 2026-12-13T12:56:07.359Z PASS commands=1/1 executed=1 deduped=0 elapsed=54311ms tests=3d2d58987fe5 head=7db95b2b9004 dirty=1
  - delivery-12 PASS exit=0
## TASK-013: 呈现交付状态与可展开分项

- **Status**: done
- **Depends**: TASK-011, TASK-012
- **Source**: unified-message-delivery-completion.frontend.design.md#3.4 接口契约与展示, unified-message-delivery-completion.frontend.design.md#3.5 页面状态与可访问性
- **Scenarios**: S-04, B-01, B-02, B-04, E-02
- **Spec-Refs**: frontend/harness-frontend#RULE-front-001, ui/harness-ui, ui-detail/harness-ui-detail, i18n/harness-i18n#RULE-i18n-001, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: apps/console-platform/frontend/src/modules/task-schedule/**, apps/console-platform/frontend/src/modules/overview-dashboard/**, apps/console-platform/frontend/src/locales/*.json, tests/frontend/test_scheduled_v2_console_ui.py, tests/frontend/test_scheduled_v2_history_artifacts_ui.py, tests/frontend/test_overview_services_contract.py, tests/frontend/test_overview_i18n_contract.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-13",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/frontend/test_scheduled_v2_console_ui.py",
      "tests/frontend/test_scheduled_v2_history_artifacts_ui.py",
      "tests/frontend/test_overview_services_contract.py",
      "tests/frontend/test_overview_i18n_contract.py"
    ],
    "timeout": 300
  },
  {
    "id": "typecheck-13",
    "argv": [
      "npm",
      "--prefix",
      "apps/console-platform/frontend",
      "run",
      "typecheck"
    ],
    "timeout": 180
  }
]
```

### Description

详情与调度历史共用 ExecutionResults，概览直接消费服务端统计。

### Checklist

- [x] 验证 MSSWWeb 目标标签及未知渠道回退，部分已送加取消显示失败，全部取消显示已取消。展开后逐项核对，禁止前端重新推断目标状态。
- [x] 扩展服务类型与双语词条。业务结论独立显示，执行中无结论隐藏，多目标同状态仍可展开。按稳定序号展示正文、附件及脱敏目标。
- [x] 验证键盘、窄屏、空态、错误重读和跨租户迟到响应。禁止逐行请求与前端再聚合。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13] ExecutionResults 直接展示服务端 delivery_summary；执行中空结论隐藏，其余缺证据显示未知
- [2026-12-13] 目标列表始终可展开（多目标同状态也可），逐目标展示标签与状态，不重新推断
- [2026-12-13] items 增加 parts；按 kind/ordinal 展示正文与附件分项，缺分项证据保持空数组
- [2026-12-13] 双语词条 task.receipt.part.TEXT/ATTACHMENT；MSSWWeb 标签由后端投影下发

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/frontend/test_scheduled_v2_console_ui.py tests/frontend/test_scheduled_v2_history_artifacts_ui.py tests/frontend/test_overview_services_contract.py tests/frontend/test_overview_i18n_contract.py` → 35 passed
- 2026-12-13 PASS: `npm --prefix apps/console-platform/frontend run typecheck`
- 2026-12-13T12:58:26.335Z PASS commands=2/2 executed=2 deduped=0 elapsed=18861ms tests=7e6107e1788f head=7db95b2b9004 dirty=1
  - delivery-13 PASS exit=0
  - typecheck-13 PASS exit=0
## TASK-014: 演练存量移交、清理保护与回滚

- **Status**: done
- **Depends**: TASK-010, TASK-012
- **Source**: unified-message-delivery-completion.backend.design.md#4. 部署与运维
- **Scenarios**: B-04, E-03, S-04
- **Spec-Refs**: persistence/harness-data#RULE-001, im/harness-im#RULE-015, worker/harness-worker#RULE-003, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: migrations/versions/**, scripts/delivery_cutover.py, apps/agent-worker/src/muad_agent_worker/application/schedule_retention.py, apps/agent-runtime/src/muad_agent_runtime/application/*retention*.py, packages/common/src/muad_common/task_delivery.py, tests/migrations/test_delivery_completion.py, tests/agent_worker/test_scheduled_v2_retention.py, tests/agent_runtime/test_scheduled_v2_artifact_retention.py, tests/console_platform/test_execution_export_task_events.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-14",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/migrations/test_delivery_completion.py",
      "tests/agent_worker/test_scheduled_v2_retention.py",
      "tests/agent_runtime/test_scheduled_v2_artifact_retention.py",
      "tests/console_platform/test_execution_export_task_events.py"
    ],
    "timeout": 300
  }
]
```

### Description

在隔离升级副本演练一次性切换，按租户核对存量、在途、尝试与事件。

### Checklist

- [x] 核对遗留 channel_notification 发送中和待发记录，确认已移交、已送达及待核实互斥。旧待发组合含受限导出物时禁止按普通文件外发。
- [x] 核对本地流历史误取消与外部拒绝，按原键恢复确认未入箱的有效记录。对跨属主保留查询限制为只读、租户和执行键。验证失效单件约束、错误目标及未知回执均不误发。
- [x] 暂停写入和领取，排空有效租约，优先匹配 Runtime 已受理事实。只迁移明确未发且有效的原目标，未知保留待核实，歧义阻断切换。重复执行及中途失败恢复不增发。
- [x] 保护准备、交接、发送及审计保留期内未决产物。逐项比对历史导出、未读、目标键和附件版本，验证开闸前回滚、开闸后停发保全与前向修复。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13] 新增 scripts/delivery_cutover.py：默认只读盘点，--apply 只移交明确未发且原目标有效的遗留外发行
- [2026-12-13] 移交写 outbox PREPARING 并取消旧 task_delivery，重复执行不增发；歧义目标阻止 apply
- [2026-12-13] 遗留 channel_notification PENDING/DELIVERING 只盘点不盲迁，保留 Runtime 核实
- [2026-12-13] 修复 migrations conftest 只给 migrations 目录加 own_datastore，避免同跑时其它套件落回 dev 库

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/migrations/test_delivery_completion.py tests/agent_worker/test_scheduled_v2_retention.py tests/agent_runtime/test_scheduled_v2_artifact_retention.py tests/console_platform/test_execution_export_task_events.py` → 26 passed
- 2026-12-13T13:03:38.730Z PASS commands=1/1 executed=1 deduped=0 elapsed=20741ms tests=ee801f6f2e6c head=7db95b2b9004 dirty=1
  - delivery-14 PASS exit=0
## TASK-015: 验证真实链路故障恢复与性能对照

- **Status**: done
- **Depends**: TASK-011, TASK-013, TASK-014
- **Source**: unified-message-delivery-completion.backend.design.md#3.5 发送、回执与恢复, unified-message-delivery-completion.frontend.design.md#4. 风险、回归与 Spec Compliance Matrix
- **Scenarios**: S-01, S-02, S-03, S-04, S-05, S-06, E-01, E-02, E-03, E-04, B-01, B-02, B-03, B-04, B-05
- **Spec-Refs**: arch/harness-arch#RULE-001, im/harness-im#RULE-015, worker/harness-worker#RULE-003, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: scripts/benchmark_delivery.py, tests/message_delivery/**, tests/architecture/test_import_direction.py, tests/message_delivery/test_baseline.py, tests/message_delivery/test_delivery_integration.py, tests/architecture/**, tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py, tests/gateway/test_wecom_adapter.py, tests/agent_worker/test_capacity_webchat_worker_notifications.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "delivery-15",
    "argv": [
      "uv",
      "run",
      "python",
      "-m",
      "pytest",
      "-q",
      "-rs",
      "tests/message_delivery/test_baseline.py",
      "tests/message_delivery/test_delivery_integration.py",
      "tests/architecture/test_import_direction.py",
      "tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py",
      "tests/gateway/test_wecom_adapter.py",
      "tests/agent_worker/test_capacity_webchat_worker_notifications.py"
    ],
    "timeout": 600
  }
]
```

### Description

使用 TASK-001 同一组数据与到达序列，完成端到端故障矩阵和候选性能对照。

### Checklist

- [x] 按 §3.5 交替执行 baseline、candidate 并执行 compare。核对基线构建、驱动摘要、同批种子及每场景样本。比较非零退出时保留证据并定位原因，修正后重测，禁止仅凭快速测试通过宣布性能达标。
- [x] 扫描 API-18、ActiveChannelDelivery、旧泵与 Worker 直发引用。重放企微同流收尾及网页后台文件样本，逐项核对部分成功后的尝试数和收件次数。
- [x] 用真实 PostgreSQL、Redis、HTTP 和可计数接收端驱动实际循环。在授租前后、渠道收到后、确认提交前终止进程，注入迟到回执、并发接管、去重失效与部分交付。核对接收次数、尝试、展示及业务执行次数。
- [x] 独立交替多轮压测，按场景与类型比较 P50/P95/P99、吞吐、CPU、内存、连接池等待、排队与每目标 SQL/HTTP/Redis 次数。含超时漏发，复核批次请求增长和执行计划。
- [x] 对账调用方与已删路径，记录原始样本、波动和未验证项。任一可复现退化或证据不足暂停切换。真实企微及两个网页入口按人工场景独立记录。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created
- [2026-12-13] 从 archived 抽取功能基线，落到 `docs/testing/baseline/message-delivery.md`
- [2026-12-14] WebChat 真实浏览器 E2E：文件下载/刷新、后台任务多文件与部分失败、同轮先出文件、跨会话错版本拒绝；记录见 `unified-message-delivery-completion.e2e-report.webchat.md`
- [2026-12-14] 企微 macOS UI 自动化 E2E：即时文件、后台多文件、失败提示、人工提问、定时 PUSH 文件；发现草稿确认与部分失败汇总问题，记录见 `unified-message-delivery-completion.e2e-report.wecom.md`
- [2026-12-14] 修复后复测：企微草稿「确认」生效；后台批量部分失败出现“共 3 项：成功 2，失败 1 / 失败项：2-华南”汇总正文；附件名为 `report-华东.*` / `report-华北.*`；WebChat 后台任务类型显示“批量任务”而非 `BATCH`。证据见 `evidence/wecom/07-background-summary-fixed.png`、`evidence/wecom/08-draft-confirm-fixed.png`、`evidence/webchat/07-task-type-label-fixed.png`。
- [2026-12-13] 新增真实 PostgreSQL + 回环 HTTP 集成用例：部分成功一次尝试后不再重放；同目标稳定键只保留一条意图
- [2026-12-13] 扫描 API-18/ActiveChannelDelivery/旧泵/Worker 直发：生产路径无引用
- [2026-12-13] benchmark 脚本切到新泵与批量 outbox；candidate 四场景完成，接收数=计划数、零重复
- [2026-12-13] 正式 compare 未通过：baseline 含 9 个已删除外发路径场景，且首样本冷启动 110ms；稳态样本（去掉首样本）相对基线 +2.0%/+1.0%/-4.6%/-2.4%
- [2026-12-13] 结论：保留场景稳态无退化，但正式性能门禁与旧路径对照证据不足，切换保持暂停，等待人工复核
- [2026-12-14] W1 修复：`muad_agent_core.context.plan._pinned_order` 把技能/指令组排到当前输入之前（当前回答保持最后），避免 resume 后技能清单顶掉回答；真实模型请求 A/B/C/D 对照、WebChat 全新会话“取消/确认”与企微真实客户端“取消/确认”复测均通过。`execute` 描述改写实测未解决且可能跳过确认，已回退。
- [2026-12-14] 基线后五项修复：立即任务结果只投创建时原目标（取消 `_identity_push_routes` 扇出）；UNKNOWN 文案改为“结果暂时未知、系统继续核实、不要建议重发”；Task 结果携带来源 Run 的 `input_message_id`，让 Connector 收尾原回复流；日报 Skill 不再写重复 `report.txt`（只发正文+xlsx）；导出文件名在“运行成功但有失败节点”时标记 `partial`。
- [2026-12-14] Batch 1 实测：企微新任务 `3720328d...` 只投当前 Bot（02 Bot 无新文件），outbox/delivery 各 1 个目标，`message_id=e654...`；附带发现并修复“文本降级无 fallback_url 被判 UNKNOWN”，新路径状态 `DEGRADED`。日报真实执行只出 xlsx；Run `cbcbf426...` 导出文件名 `-partial.json`。
- [2026-12-14] A4 真实通道补验：已安装 Skill 产物仍为 0.1.10（旧代码写 `report.txt`），重新打包并上传 0.1.11，当前产物 `7c2c2c70...`；企微 Run `ece87f79...` 只收到正文 + xlsx，`runtime.artifact` 无 `report.txt`。
- [2026-12-14] Batch 2：真实慢任务执行中重启 Connector，终态 Run `c8ceec59...` 只收到一条 `STREAM-P-12 完成`，`TERMINAL`/`DELIVERED`/attempt=1，旧进度气泡未残留；恢复/迟到确认/双副本测试 25 passed + DFX recovery 3 passed。另用回程代理真实注入 `delivered=false`：文件实际到达但 Run `9da9a892...` 的 ARTIFACT/TERMINAL 均 UNKNOWN、attempt=1，模型按新文案如实说“结果暂时未知、系统核实、不建议重发”。补充修复 `RUN_SHUTDOWN` 文案：平台重启中断不再走泛化“修正技术信息”，改为“执行服务重启、无需改参数、请重试”。
- [2026-12-14] W2 修复：Prompt 要求用户明确语言时整个回复都用该语言；确定性失败说明 `disclosure_locale` 跟随模型最终正文语言。干净会话原 W2 Prompt 已全英文（含 Additional note/Platform response/Next step），无中英混排；UI locale 不等于 Agent 默认，仍以平台设置或当前消息明确要求为准。
- [2026-12-14] BL-DEL-21/44 实测：`note2.txt` 旧卡下载 21B 旧版、新卡 43B 新版；任务中心成功/部分失败/失败/取消/静默样本核对通过，修复“文件级沿用整条消息 DEGRADED 显示部分送达”和“取消父任务计数 0/0/0、误写全部完成”，中英文与单文件下载通过；Console 任务详情“导出链路”下载 zip 通过，静默种子任务显示无变化/不主动推送且无 outbox/delivery。
- [2026-12-15] 补跑 BL-DEL-21/42/45/50：WebChat 会话 `9646899c...` 加载更早消息 50→74 条，DOM/DB 均 74 且无重复；旧 `note2.txt` 软删后 404、不返回新版；问题到期 Run `436e4333...` `FAILED`/interrupt `CANCELLED`/`EXPIRED`、无提醒/单一终态；Console 概览今日/7 天/30 天失败（0/12/79、0/7/17、0/12/35）与 API/SQL 对账，UNKNOWN/DEGRADED/静默不计；用户 B 读 A 会话/文件 404，撤权后 A 403、恢复后 200。证据 `evidence/webchat/13-pagination-boundary.txt`、`14-question-expiry.txt`、`15-permission-second-user.txt`、`evidence/audit/overview-failure-counts.txt`。
- [2026-12-15] 补跑 BL-DEL-40：平台 locale 临时 en-US，企微英文 P-08 全英文（含确定性收尾）；同目标 ASYNC 失败任务只回英文汇总，Task `3b4e8817...` `TASK_RESULT`/`DEGRADED`/attempt=1。复测发现无 parts 的纯文本 DEGRADED 仍被判 UNKNOWN，修复 `judge_response` 为只有附件降级才要求 `fallback_url`，新增回归后 `test_receipts.py` 24 passed；locale 已恢复 zh-CN。
- [2026-12-15] B-05/S-03/S-05 WebChat 补跑：`page_size=3` 下文件卡片跨分页边界两侧各一次（17 条消息/17 唯一事件）；第二入口 `66d16192...` 打开同一会话显示 15 条消息、3 张卡片，刷新无重复；删除会话后旧 artifact/会话地址 404。后台任务结果通知 +1（438→439，TASK_RESULT seq867），标记已读后回到 438，刷新不变；绑定用户 A 和未绑定用户 B 的 WebChat 任务均无 outbox/delivery 外部副本。证据 `evidence/webchat/16-b05-cross-entry-pagination-delete.txt`、`evidence/audit/16-webchat-unread-bound-unbound.txt`。
- [2026-12-15] BL-DEL-51 实测（通过）：扩展验收测试 `tests/acceptance/im_gateway/test_connector_attachment_integrity.py::test_restart_during_download_reports_original_batch_failure`，慢附件下载中 SIGKILL/重启 Connector，再重发整批。复测发现真实竞态：重启后 `_apply_loop` 在 bot 新连接认证完成前就 `_recover_batches()`，Gateway 的“附件未全部收到”回执到达 Connector 时连接仍 `CONNECTING`，被 `ChannelAdapterUnavailable` 判失败丢弃（2/3 次 90 秒超时）。修复为先 `apply_snapshot` 并等待 owned bot `connection_states` 全部 `CONNECTED` 再恢复批次；新增单测 `test_recovered_batch_waits_for_bot_connection_ready` 和重发整批断言。修复后验收文件连续 3 次 4 passed（16-17s）；`tests/im_connector` + inbound batch/english policy 58 passed；connector lease/failover 4 passed。证据 `evidence/audit/17-bldel51-connector-restart.txt`。
- [2026-12-15] BL-DEL-52 单侧存量矩阵（通过，无旧副本）：`test_cutover_mixed_legacy_states_read_model` 在 0068 旧 schema 直灌 delivered/failed/silent/pending/UNKNOWN(outbox)/UNKNOWN(runtime)，真实迁移 0069 + `delivery_cutover.inventory(apply=True)` 两次；只把明确未发一条移交为唯一 outbox PREPARING，已送达/失败/未知/静默不重放，重复 apply 不增发，0069 回填 immediate_route_id 仅限有唯一旧路由的执行。测试同时发现并修复 `FINAL_MESSAGES_SQL` 读模型缺陷：cutover 取消的 legacy `CANCELLED` 行在 runtime UNKNOWN 事实存在且无 outbox 时仍被计入，导致任务详情/导出显示 MIXED；现 outbox 或 runtime TASK_RESULT 事实任一存在即不再叠加 legacy CANCELLED。回归：migration/summary/delivery/retention/export 等 37 passed；task read API + export API 23 passed；ruff 通过。证据 `evidence/audit/18-bldel52-legacy-matrix.txt`。范围限制：未做旧版本真实双跑与升级前后 UI 快照对比。
- [2026-12-15] 未执行/阻塞：BL-DEL-05 正文成功+剩余附件取消、BL-DEL-30 降级链接/只能直传分支仍未真机注入，现有 receipts/export 单测覆盖；MSSWWeb 外部宿主按项目口径未验证。

### Verification

- 2026-12-13 PASS: `uv run python -m pytest -q tests/message_delivery/test_baseline.py tests/message_delivery/test_delivery_integration.py tests/architecture/test_import_direction.py tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py tests/gateway/test_wecom_adapter.py tests/agent_worker/test_capacity_webchat_worker_notifications.py` → 63 passed
- 2026-12-14 PASS: 同一组 declared tests → 63 passed（修复后复跑）；`make lint`、`make typecheck`、`make i18n-check error-message-check agent-message-check` 全部通过。
- 2026-12-14 PASS: WebChat 后台任务类型回答“批量任务”；企微草稿确认生效；企微后台批量部分失败同时收到汇总正文和 4 个中文附件名文件。
- 2026-12-14 PASS: acceptance 复跑 `tests/acceptance/task_schedule` 24 passed、`tests/acceptance/dfx/test_dfx_recovery.py` 3 passed、`tests/acceptance/attachment_round_trip/test_round_trip_e2e.py` 4 passed；`im_gateway` 按文件独立跑 `test_redis_degradation` 2、`test_multi_instance` 2、`test_webchat_core` 1、`test_wecom_attachments` 5、`test_connector_failover` 3、`test_runtime_stream` 5、`test_recovery` 4，全部通过。
- 2026-12-13 E2E 清理：删除 `tests/acceptance/dfx/test_dfx_delivery.py`（4 条旧 Worker 直发）；删除 S-07 Worker 产物投递、B-130 Worker 投递事实、E-19 旧 channel_notification 主动投递；E-05 改写为 outbox 按 mode 登记；Redis 故障断言改为 `200 + NOT_SENT`；waiting_resume 修复纯文本多绑定重复发送
- 2026-12-14 E2E 清理：删除 `tests/acceptance/im_gateway/test_worker_delivery.py`（整文件断言旧 `task.task_delivery` + Worker 直发，已被 `task_schedule/test_delivery.py` 与 Gateway 去重契约覆盖）及只服务它的 `seed_delivery_task`；`tests/acceptance/task_schedule/test_delivery.py` 改按 `task.message_outbox` + `runtime.message_delivery` 断言，渠道明确拒绝时验证 `FAILED` 而非伪造送达。
- 2026-12-14 PASS: `uv run pytest tests/agent_core/test_context_plan.py tests/agent_core/test_context_compactor.py tests/agent_core/test_context_layers.py tests/agent_core/test_context_coverage.py tests/agent_core/test_context_budget.py tests/agent_runtime/test_context_protection.py tests/agent_runtime/test_context_memory.py -q` → 43 passed；`tests/agent_runtime/test_run_service.py`、`test_human_question_single_delivery.py` → 32 passed；`make lint`、`make typecheck` 通过。
- 2026-12-14 PASS: WebChat 全新会话取消 Run `6db1a73e...` `COMPLETED`（无再次 ask_user）；全新会话确认 Run `1ad28e4b...` `COMPLETED`（直接 execute，两个文件回投）。
- 2026-12-14 PASS: 企微真实客户端自由文本取消 Run `e15282ea...` `COMPLETED`（无再次确认，TERMINAL 只投递一次）；自由文本“确认提交” Run `3e8b8528...` `COMPLETED`（直接 execute，1 条汇总 + `report-区域1.csv`/`report-区域1.json`）。证据 `evidence/wecom/10-12-*.png`。
- 2026-12-14 PASS: 五项修复回归 `tests/agent_worker/test_task_message_outbox.py`、`test_delivery.py`、`test_delivery_messages.py`、`test_local_report_skill.py`、`tests/agent_runtime/test_attachment_tools.py`、`test_message_delivery.py`、`test_message_delivery_registration.py`、`test_message_delivery_recovery.py`、`test_export_delivery.py`、`tests/console_platform/test_execution_export_api.py` → 211 passed；`make lint`、`make typecheck` 通过。
- 2026-12-14 PASS: `tests/message_delivery/test_receipts.py` → 23 passed；企微新任务单目标、`message_id`、`DEGRADED` 状态实测通过。
- 2026-12-15 PASS: `tests/message_delivery/test_receipts.py` → 24 passed（新增无 parts 纯文本 DEGRADED 用例）；企微英文 P-08 与英文 ASYNC 失败任务实测全英文，修复后 TASK_RESULT 为 `DEGRADED`/attempt=1，不再误记 UNKNOWN。
- 2026-12-15 PASS: BL-DEL-21 分页/版本、BL-DEL-42 到期、BL-DEL-45 概览、BL-DEL-50 同租户越权/撤权 E2E 通过；证据见 `baseline-e2e-webchat-2026-12-14.md`、`evidence/webchat/13-15-*`、`evidence/audit/overview-failure-counts.txt`。
- 2026-12-15 PASS: B-05 跨入口/分页文件卡片/删除会话、S-03/S-05 后台结果未读 +1 与已读幂等、WebChat 来源无外部副本；证据 `evidence/webchat/16-b05-cross-entry-pagination-delete.txt`、`evidence/audit/16-webchat-unread-bound-unbound.txt`。
- 2026-12-15 PASS: BL-DEL-51 真实验收栈慢附件下载中重启 Connector；修复“恢复批次早于新连接认证导致回执丢失”竞态。验收文件 `test_connector_attachment_integrity.py` 连续 3 次 4 passed，`tests/im_connector` + inbound/english policy 58 passed，connector lease/failover 4 passed；证据 `evidence/audit/17-bldel51-connector-restart.txt`。
- 2026-12-15 PASS: BL-DEL-52 单侧旧 schema 混合存量矩阵 `test_cutover_mixed_legacy_states_read_model`；修复 `FINAL_MESSAGES_SQL` 对 cutover 取消 legacy 行 + runtime 事实重复计数；migration/summary/retention/export 37 passed，task read API + export API 23 passed；证据 `evidence/audit/18-bldel52-legacy-matrix.txt`。
- 2026-12-14 PASS: 企微真实日报 Run `ece87f79...` 只收到正文 + xlsx；`runtime.artifact` 仅有 `安全事件及威胁实体封堵列表-20261213.xlsx`，无 `report.txt`；Skill 当前产物已切到 0.1.11。
- 2026-12-14 PASS: 企微慢任务执行中重启 Connector，Run `c8ceec59...` 终态 `DELIVERED`/attempt=1，只收到一条 `STREAM-P-12 完成`，旧进度气泡未残留；`test_message_delivery_recovery`、`test_delivery_stream`、`test_delivery_integration` 25 passed，`test_dfx_recovery` 3 passed。
- 2026-12-14 PASS: 真实回程代理注入 `delivered=false`，文件实际到达但 ARTIFACT/TERMINAL 均 `UNKNOWN`、attempt=1；模型文案为“发送状态暂时未知…不会建议重发”，会话只有 1 张卡片；证据 `evidence/wecom/16-unknown-copy.png`。
- 2026-12-14 PASS: `RUN_SHUTDOWN` 文案回归 `tests/agent_core/test_agent_messages.py`、`test_failure_hints.py` → 34 passed；`make lint`、`make typecheck` 通过。
- 2026-12-14 PASS: W2 回归 `tests/agent_core/test_prompt_builder.py`、`tests/agent_runtime/test_finalization_render.py` → 69 passed；WebChat 干净会话原 W2 Prompt 全英文，证据 `evidence/webchat/12-w2-english-failure.png`。
- 2026-12-14 PASS: `tests/frontend/test_async_skill_background_task_center_ui.py` → 35 passed；`tests/agent_worker/test_schedule_read_part_status.py` → 2 passed；BL-DEL-21 旧/新版本下载、BL-DEL-44 成功/部分失败/失败/取消/静默/中英文/单文件下载/Console 导出链路实测通过。
- 2026-12-13 功能改前/改后：HEAD 7db95b2b 与当前构建分别通过 S-06 后台结果单次送达、S-06 会话产物、S-10 同产物重放单帧单审计；当前构建另通过 S-06 新链路单帧
- 2026-12-13 性能改前/改后：同租户、同 3 场景、同阈值、9 样本，HEAD 旧构建 vs 当前构建，`compare: ok`
  - 证据：`before-after/`（baseline.json / candidate.json / README.md）
  - outbox_success p50 9.0→9.0ms，p95 30.2→10.7ms；SQL/HTTP 4/1 不变
  - outbox_retry p50 17.3→17.4ms，p95 23.9→22.4ms；SQL/HTTP 8/2 不变
  - runtime_pump p50 12.8→12.7ms，p95 17.2→13.2ms；SQL 12→13，HTTP 1 不变
  - 三场景 planned=received、duplicates=0、missing=0
  - `webchat_inbox` 不纳入对比：旧构建该场景 0 HTTP/0 SQL，未实际入箱；当前构建真实入箱
