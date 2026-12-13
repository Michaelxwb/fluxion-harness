---
{"version":1,"requirement":"unified-message-delivery-completion"}
---

# 统一消息与产物投递

[PRD](unified-message-delivery-completion.prd.md) · [审计](unified-message-delivery-completion.audit.md) · [后端](unified-message-delivery-completion.backend.design.md) · [前端](unified-message-delivery-completion.frontend.design.md) · [人工验收](unified-message-delivery-completion.scenarios.md)

TASK-001 先冻结含工作区改动的基线。随后按 Depends 推进，涉及同一文件的改动串行合入，尤其是 run_service.py 的登记与网页投影。各任务在隔离环境验证，统一切换前禁止部署中间版本。

- US-01 / FEAT-01、02 覆盖 TASK-002、004、007 至 011。US-01 / FEAT-03 覆盖 TASK-003、005 至 009、015。
- US-02 / FEAT-04 覆盖 TASK-004、012 至 014。US-03 / NFR-ARCH-01 覆盖 TASK-002、006、008、009、012、015。
- NFR-PERF-01 与 NFR-REL-01 由 TASK-001 和 015 对照，故障与迁移分项随所属任务验证。新增测试文件由对应任务创建。声明命令只覆盖相关自动化回归，实测与人工验收另存证据。

## TASK-001: 冻结收件行为与性能基线

- **Status**: draft
- **Depends**:
- **Source**: unified-message-delivery-completion.backend.design.md#3.5 发送、回执与恢复
- **Scenarios**: S-01, S-02, S-03, S-05, S-06, B-01, B-02, B-03
- **Spec-Refs**: worker/harness-worker#RULE-003, im/harness-im#RULE-015, test/harness-test#RULE-test-001
- **Paths**: scripts/benchmark_delivery.py, tests/message_delivery/test_baseline.py, tests/agent_worker/test_delivery_messages.py, tests/agent_worker/test_schedule_delivery_target.py, tests/agent_runtime/test_human_question_single_delivery.py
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
      "tests/agent_runtime/test_human_question_single_delivery.py"
    ],
    "timeout": 300
  }
]
```

### Description

在任何产品改动前保存可复跑的基线和逐目标收件矩阵。

### Checklist

- [ ] 冻结实际 HEAD、暂存与未暂存补丁、未跟踪源码、依赖锁、迁移、设置与数据种子。可重建副本和脱敏样本放隔离证据目录，记录摘要与位置。
- [ ] 对正文、提问、文件、失败和取消记录收件人、次数、内容、版本、未读和等待时间。覆盖空闲首条、突发、持续负载、慢目标与跨租户竞争。
- [ ] 复用仓库压测设施，以小样本测试统计漏发、超时、重复数与分位数。真实负载和两网页入口的基线另行记录，禁止用单测耗时替代。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-002: 建立独立包并统一消息身份

- **Status**: draft
- **Depends**: TASK-001
- **Source**: unified-message-delivery-completion.backend.design.md#3.1 方案选择
- **Scenarios**: S-01, S-02, S-03, B-02
- **Spec-Refs**: arch/harness-arch#RULE-001, worker/harness-worker#RULE-003, im/harness-im#RULE-015, test/harness-test#RULE-test-001
- **Paths**: pyproject.toml, uv.lock, packages/message-delivery/**, apps/*/pyproject.toml, apps/console-platform/backend/pyproject.toml, apps/*/Dockerfile, build/docker-build/Dockerfile.*, apps/agent-runtime/src/muad_agent_runtime/application/**, apps/agent-worker/src/muad_agent_worker/application/task_message_outbox.py, apps/agent-worker/src/muad_agent_worker/delivery/records.py, tests/agent_runtime/**, tests/agent_worker/**, tests/architecture/test_import_direction.py, tests/message_delivery/test_identity.py, tests/contracts/test_delivery_message_contract.py, tests/agent_runtime/test_message_delivery.py, tests/agent_worker/test_task_message_outbox.py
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

- [ ] 补齐 workspace、sources、消费方依赖、py.typed 和锁文件。核验冻结安装、两套镜像入口及五个应用的独立导入。包只依赖标准库与 contracts。
- [ ] 将 Run、执行、提问、显式交付键迁到 identity.py。保留 contracts 的目标哈希与线格式校验，删除手拼键、原函数及旧导出，同步夹具。
- [ ] 逐字对比存量键、重放及独立重发样本，架构测试拦截反向依赖。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-003: 统一回执与分项证据契约

- **Status**: draft
- **Depends**: TASK-002
- **Source**: unified-message-delivery-completion.backend.design.md#3.4 接口和事务
- **Scenarios**: S-03, E-01, E-02
- **Spec-Refs**: arch/harness-arch#RULE-001, im/harness-im#RULE-015, api/harness-api, im/harness-im#RULE-021, test/harness-test#RULE-test-001
- **Paths**: packages/message-delivery/src/muad_message_delivery/receipts.py, packages/contracts/src/muad_contracts/delivery.py, packages/contracts/src/muad_contracts/__init__.py, apps/im-connector/src/muad_im_connector/outbound.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/gateway_delivery_client.py, tests/message_delivery/test_receipts.py, tests/contracts/test_delivery_message_contract.py, tests/agent_runtime/test_gateway_delivery_client.py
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

- [ ] 覆盖严格封套、文本省略 outcome、矛盾标记、占位、坏响应、真实降级和仅直传。区分建连失败、读取超时和确定拒绝。
- [ ] 验证有界正文与附件顺序、分项数、重复或缺失证据。已部分成功禁止整条重试，明确未尝试与未知分别记录，日志及回执摘要脱敏。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-004: 交付存储与目标冻结迁移基础

- **Status**: draft
- **Depends**: TASK-002
- **Source**: unified-message-delivery-completion.backend.design.md#3.3 数据与身份
- **Scenarios**: B-02, B-04, E-03
- **Spec-Refs**: persistence/harness-data#RULE-001, worker/harness-worker#RULE-003, im/harness-im#RULE-015, persistence/harness-data#RULE-data-001, test/harness-test#RULE-test-001
- **Paths**: migrations/versions/**, apps/agent-worker/src/muad_agent_worker/infrastructure/models/**, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py, packages/contracts/src/muad_contracts/delivery.py, tests/migrations/test_delivery_completion.py, tests/migrations/test_message_delivery_assistant_kind.py, tests/agent_worker/test_delivery_routes.py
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

- [ ] 核对实际 Alembic 头，新增可空 immediate_route_id 与同属主外键。按租户从原始 PUSH 记录回填，覆盖作废占位、无路由与歧义，禁止任选目标。
- [ ] 补齐准备、取消、未知、移交状态约束及到期扫描索引。复用原尝试及分项 JSON，验证唯一键、软删、升级前数据和开放发送前回滚。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-005: 封闭 Gateway 与 Connector 重放路径

- **Status**: draft
- **Depends**: TASK-003
- **Source**: unified-message-delivery-completion.backend.design.md#3.5 发送、回执与恢复
- **Scenarios**: S-03, E-01, E-02, E-03
- **Spec-Refs**: im/harness-im#RULE-015, im/harness-im#RULE-007, im/harness-im#RULE-023, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: apps/im-gateway/src/muad_im_gateway/api/delivery.py, apps/im-gateway/src/muad_im_gateway/application/**, apps/im-gateway/src/muad_im_gateway/infrastructure/**, apps/im-connector/src/muad_im_connector/outbound.py, apps/im-connector/src/muad_im_connector/reply_store.py, apps/im-connector/src/muad_im_connector/channels/wecom/**, packages/im-core/src/**, tests/gateway/test_delivery_api.py, tests/gateway/test_delivery_protocol.py, tests/gateway/test_artifact_delivery.py, tests/im_connector/test_outbound_frame_pacing.py, tests/im_connector/test_reply_store_ttl.py, tests/im_connector/test_delivery_replay.py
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
      "tests/im_connector/test_delivery_replay.py"
    ],
    "timeout": 300
  }
]
```

### Description

将持久外发的发送资格与真实分项回执贯穿两端。

### Checklist

- [ ] Gateway 复核服务、租户、路由、产物与指纹。Redis 占位不可用且明确未派发时返回可恢复未发，入流后不明转未知。
- [ ] Connector 发送前原子占位。真实 Redis 验证并发、升代、键过期、丢失和命令重复消费。仅有未发证据才释放，保留 bot 租约、原流收尾与进度。
- [ ] 按冻结顺序调用共享判定，部分成功后停止整条重放。验证仅直传、签名链接、失败和未知附件的接收次数。
- [ ] 归档时核对 IM Conventions。✅ 明确未派发才释放持久发送占位。❌ 读超时或去重证据丢失后直接放行。入站去重维持原规则。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "im/harness-im",
    "ref": "RULE-015",
    "before": "业务执行、产物生成和渠道交付必须是可独立对账的事实。交付可重试时沿用稳定交付身份，不得重跑业务；发送结果未知时不得自动重发。DEGRADED 只有在实际交付替代形式时成立，未交付不得渲染为已送达。",
    "rule": "业务执行、产物生成和渠道交付必须是可独立对账的事实。交付可重试时沿用稳定交付身份，不得重跑业务；发送结果未知时不得自动重发。DEGRADED 只有在实际交付替代形式时成立，未交付不得渲染为已送达。 持久外发须在发送前按逻辑身份原子占位。去重证据丢失、命令重放或租约过期均不得单独作为未发证明。过期尝试须有界结算，迟到确认仅能核实同一目标同一尝试且无更新事实的未知结果。部分成功保留分项证据，禁止整条重发。",
    "evidence": "后端设计 §3.5，E-01 至 E-03。同步修正 Conventions 中出站失败释放占位的示例。"
  }
]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-006: 抽取单次投递并让真实泵恢复过期租约

- **Status**: draft
- **Depends**: TASK-003, TASK-004
- **Source**: unified-message-delivery-completion.backend.design.md#3.5 发送、回执与恢复
- **Scenarios**: E-01, E-02, E-03
- **Spec-Refs**: arch/harness-arch#RULE-001, im/harness-im#RULE-015, persistence/harness-data#RULE-001, worker/harness-worker#RULE-003, worker/harness-worker#RULE-012, test/harness-test#RULE-test-001
- **Paths**: packages/message-delivery/src/muad_message_delivery/dispatch.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery*.py, apps/agent-runtime/src/muad_agent_runtime/metrics.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/gateway_delivery_client.py, tests/message_delivery/test_dispatch.py, tests/agent_runtime/test_message_delivery.py, tests/agent_runtime/test_message_delivery_settle_interval.py, tests/agent_runtime/test_message_delivery_recovery.py, tests/agent_runtime/test_capacity_webchat_delivery_pump.py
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
      "tests/message_delivery/test_dispatch.py",
      "tests/agent_runtime/test_message_delivery.py",
      "tests/agent_runtime/test_message_delivery_settle_interval.py",
      "tests/agent_runtime/test_message_delivery_recovery.py",
      "tests/agent_runtime/test_capacity_webchat_delivery_pump.py"
    ],
    "timeout": 300
  }
]
```

### Description

将领取、资格复核、续租、限时发送和确认抽到 dispatch.py，Runtime 注入事务、时钟、策略和发送端口。

### Checklist

- [ ] 泵按租户限量锁取，提交后联网。持锁校验尝试和代次，原子落主行与尝试。复用同次有效设置，失租停止，设置失败不耗发送预算。
- [ ] 维护循环按数据库时钟扫描过期发送。无确证转未知，只有同代同尝试且无更新事实才接受可信迟到确认。保留其他租约消费者行为。
- [ ] 在真实 PostgreSQL 重启消费循环，覆盖直接领取竞争、续租、过期、耗尽和迟到确认。记录恢复时限、最老等待、部分交付和未知指标。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-007: 批量交接并复核任务与提问归属

- **Status**: draft
- **Depends**: TASK-006
- **Source**: unified-message-delivery-completion.backend.design.md#3.4 接口和事务
- **Scenarios**: S-01, S-02, B-02, B-03, E-01
- **Spec-Refs**: worker/harness-worker#RULE-003, persistence/harness-data#RULE-001, api/harness-api, im/harness-im#RULE-015, artifact/harness-skill#RULE-018, test/harness-test#RULE-test-001
- **Paths**: packages/contracts/src/muad_contracts/delivery.py, packages/contracts/src/muad_contracts/__init__.py, apps/agent-runtime/src/muad_agent_runtime/api/message_deliveries.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery*.py, apps/agent-worker/src/muad_agent_worker/delivery/message_outbox*.py, apps/agent-worker/src/muad_agent_worker/infrastructure/**, apps/agent-worker/src/muad_agent_worker/main.py, tests/contracts/test_delivery_message_contract.py, tests/agent_worker/test_task_message_outbox.py, tests/agent_runtime/test_message_delivery_registration.py, tests/agent_runtime/test_message_delivery.py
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
      "tests/agent_runtime/test_message_delivery.py"
    ],
    "timeout": 300
  }
]
```

### Description

原位切换 API-01 的调用两端，实现租户公平、同批受理及逐项结算。

### Checklist

- [ ] 按租户、条数和字节限批，提交后唤醒，空闲首条立即交接。每批一次设置，锁外 HTTP，按所有者、截止和尝试号回写，限制慢租户占用。
- [ ] 批读执行、修订、身份授权、当前尝试产物与直接子任务。按可信引用重建，校验终态、问题归属和目标键。发送前复核 OPEN、期限及取消，TASK 取 owner_id，RUN 保留等待中断校验。
- [ ] 验证缺项、重复、错键、冲突、整批无效和单项拒绝。提交后才回受理，丢失确认按原键重放，耗尽记未知，已受理不重复唤醒。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-008: 统一 Worker 登记并删除外发分支

- **Status**: draft
- **Depends**: TASK-007, TASK-005
- **Source**: unified-message-delivery-completion.backend.design.md#3.2 职责与选路
- **Scenarios**: S-01, S-02, S-03, B-01, B-02, B-03
- **Spec-Refs**: worker/harness-worker#RULE-003, worker/harness-worker#RULE-007, im/harness-im#RULE-015, persistence/harness-data#RULE-001, artifact/harness-skill#RULE-018, test/harness-test#RULE-test-001
- **Paths**: apps/agent-worker/src/muad_agent_worker/application/**, apps/agent-worker/src/muad_agent_worker/worker/service.py, apps/agent-worker/src/muad_agent_worker/delivery/**, apps/agent-worker/src/muad_agent_worker/main.py, tests/agent_worker/**, tests/agent_worker/test_task_service.py, tests/agent_worker/test_task_events.py, tests/agent_worker/test_task_message_outbox.py, tests/agent_worker/test_scheduled_v2_delivery.py, tests/agent_worker/test_delivery.py, tests/agent_worker/test_delivery_messages.py, tests/agent_worker/test_schedule_delivery_target.py, tests/agent_worker/test_scheduled_v2_wecom_route.py, tests/architecture/test_import_direction.py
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
      "tests/architecture/test_import_direction.py"
    ],
    "timeout": 300
  }
]
```

### Description

即时任务创建只冻结路由，成功、失败、取消经终态事务一次登记，问题在创建交互时登记。

### Checklist

- [ ] 覆盖全部终态写入路径、竞态与重放。删除预建 PUSH、反查和作废占位、outbox_written、异常直发及问题扫描。保留 JOIN、有效结果记忆、站内顺序和 persisted 确认。
- [ ] 保留即时单目标与 OUTPUT 授权扇出、修订目标、撤权告警、NONE、无变化、单文件及图片语义。准备异常可按原目标重建，无法确定目标时记录失败，禁止重新发现收件人。
- [ ] 删除 Worker 外发客户端、请求组装和回执解释，移除相关装配与替身。断言 Worker 无直发，站内入箱仅一次，业务不重跑。
- [ ] 归档时核对 Worker Conventions。✅ 交接受理与渠道确认分开记录。❌ 以旧表作为唯一外发事实或解析失败就自动重发。

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "worker/harness-worker",
    "ref": "RULE-003",
    "before": "投递意图与业务执行状态分离：PUSH 的最终结果及人工问题先持久化独立投递记录，再以稳定业务键、持久尝试和有效发送租约驱动；只有接收方明确证明送达才能确认成功，失败不得改写业务执行终态。NONE 的定时结果与问题只由任务中心读取，禁止产生投递、会话消息或通知未读。投递采用创建时的明确目标，路由失效不得猜测其他会话，跨租户扫描和崩溃恢复必须有界且可前进。Schedule 的 PUSH 目标是 Schedule 的显式配置，独立于创建入口；没有有效目标时为 NONE，任务中心 pull 始终可用。",
    "rule": "投递意图与业务执行状态分离：PUSH 的最终结果及人工问题先持久化独立投递记录，再以稳定业务键、持久尝试和有效发送租约驱动；只有接收方明确证明送达才能确认成功，失败不得改写业务执行终态。NONE 的定时结果与问题只由任务中心读取，禁止产生投递、会话消息或通知未读。即时正文采用创建时的明确目标，允许扇出的即时产物按业务授权冻结逐目标意图，路由失效不得猜测其他会话，跨租户扫描和崩溃恢复必须有界且可前进。Schedule 的 PUSH 目标是 Schedule 的显式配置，独立于创建入口；没有有效目标时为 NONE，任务中心 pull 始终可用。 Worker 持久化外发意图，Runtime 持有外发尝试与回执，站内入箱单独确认。仅确定未发且可恢复才自动重试外发。受理重放沿用原身份，不能据此确认送达。",
    "evidence": "后端设计 §3.2、§3.4、§3.6，S-02、E-01、B-02。同步修正 Conventions 中共表及解析失败即重投的旧示例。"
  }
]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-009: 精简 Runtime 登记并接入同步交付工具

- **Status**: draft
- **Depends**: TASK-005, TASK-007
- **Source**: unified-message-delivery-completion.backend.design.md#3.2 职责与选路
- **Scenarios**: S-03, E-01, E-02, E-03
- **Spec-Refs**: im/harness-im#RULE-015, im/harness-im#RULE-016, im/harness-im#RULE-021, im/harness-im#RULE-023, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/**, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery*.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_notifications.py, apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py, tests/agent_runtime/**, tests/agent_runtime/test_attachment_tools.py, tests/agent_runtime/test_export_delivery.py, tests/agent_runtime/test_message_delivery.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/agent_runtime/test_scheduled_v2_draft_events.py, tests/agent_runtime/test_run_service.py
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
      "tests/agent_runtime/test_run_service.py"
    ],
    "timeout": 300
  }
]
```

### Description

终态、预览和问题统一由登记入口派生目标键，显式工具与泵竞争同一租约。

### Checklist

- [ ] 删去业务入口重复传键与工具直发。保留受信来源和草稿校验，核实问题正文只发一次，进度流正常关闭。
- [ ] 先持久登记显式文件再立即尝试，未获租约只等原结果至调用期限。核对成功、链接降级、仅直传、超时和并发重放，终态不得重复发送。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-010: 修复网页发布、混合附件与按版本取件

- **Status**: draft
- **Depends**: TASK-001
- **Source**: unified-message-delivery-completion.backend.design.md#3.2 职责与选路
- **Scenarios**: S-05, S-06, E-04, B-05
- **Spec-Refs**: im/harness-im#RULE-im-005, im/harness-im#RULE-im-006, im/harness-im#RULE-014, im/harness-im#RULE-019, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/attachments/publication.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/webchat*.py, apps/agent-runtime/src/muad_agent_runtime/application/public_events.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_retention.py, apps/im-gateway/src/muad_im_gateway/application/webchat*.py, apps/im-gateway/src/muad_im_gateway/api/webchat.py, tests/agent_runtime/test_capacity_webchat_history_queries.py, tests/agent_runtime/test_capacity_webchat_public_projection.py, tests/agent_runtime/test_capacity_webchat_artifact_resolve.py, tests/agent_runtime/test_msswweb_cross_entry_conversation.py, tests/agent_runtime/test_capacity_webchat_retention.py, tests/gateway/test_msswweb_surface.py, tests/gateway/test_msswweb_chat_auth.py, tests/gateway/test_capacity_webchat_artifact_download.py, tests/gateway/test_capacity_webchat_gateway_sse.py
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
      "tests/gateway/test_capacity_webchat_gateway_sse.py"
    ],
    "timeout": 300
  }
]
```

### Description

API-04 复用会话发布事实，两个网页入口均可在外部连接关闭时实时显示、回放和下载。

### Checklist

- [ ] 按会话、Run、文件与版本幂等发布，提交后唤醒失败由持久流恢复。自动输出先选最新再按版本排除，失败保留已有输出，取消保留发布卡片。
- [ ] 历史只合入同页最后一条后续助手答复，保留原附件，跨页使用发布自身序号。验证页水位、查询次数、旧版缺证据、软删和清理。
- [ ] 核验外部身份、同主体跨入口、跨会话发布证明、版本及当前授权，错版本和撤权不泄露文件。禁止写外发或后台未读。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-011: 网页实时卡片与历史合并去重

- **Status**: draft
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

- [ ] 正文与附件独立判重，保留未入历史版本。覆盖空正文、同名多版、多轮、断线续读、终态刷新、取消和切换会话迟到响应。
- [ ] 验证键盘取件、不可用提示、传输和保存失败重试原版本。外部宿主按同一可见行为人工验证。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-012: 统一每目标事实、概览和导出

- **Status**: draft
- **Depends**: TASK-008, TASK-009
- **Source**: unified-message-delivery-completion.backend.design.md#3.6 统一读模型（API-03）
- **Scenarios**: S-04, B-01, B-02, B-04, E-02
- **Spec-Refs**: persistence/harness-data#RULE-001, worker/harness-worker#RULE-003, im/harness-im#RULE-015, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: packages/message-delivery/src/muad_message_delivery/summary.py, packages/contracts/src/muad_contracts/task_delivery.py, packages/contracts/src/muad_contracts/scheduling.py, packages/common/src/muad_common/task_delivery.py, apps/agent-worker/src/muad_agent_worker/application/schedule_read.py, apps/agent-worker/src/muad_agent_worker/api/**, apps/console-platform/backend/src/muad_console_platform/application/**, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/**, tests/message_delivery/test_summary.py, tests/agent_worker/test_scheduled_v2_read_api.py, tests/console_tasks/test_scheduled_v2_console_api.py, tests/console_platform/test_overview_api.py, tests/console_platform/test_task_center_deliveries.py, tests/console_platform/test_execution_export_repository.py, tests/console_platform/test_execution_export_task_events.py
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
      "tests/console_platform/test_execution_export_task_events.py"
    ],
    "timeout": 300
  }
]
```

### Description

用同一租户内事实查询和 summary.py 解释详情、历史、概览及导出，删除重复汇总。

### Checklist

- [ ] 按消息与目标对齐 Runtime、outbox、站内及历史证据，排除作废占位和移交行。区分执行中空值、待发送、缺证据、静默、混合、降级、取消和意图冲突。
- [ ] 详情与历史只统计最终消息，概览按时段内创建的根任务计失败目标，含问题且不重复计重试。校验分项序号、稳定排序、权限、导出事件和分页查询次数。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-013: 呈现交付状态与可展开分项

- **Status**: draft
- **Depends**: TASK-012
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

- [ ] 扩展服务类型与双语词条。业务结论独立显示，执行中无结论隐藏，多目标同状态仍可展开。按稳定序号展示正文、附件及脱敏目标。
- [ ] 验证键盘、窄屏、空态、错误重读和跨租户迟到响应。禁止逐行请求与前端再聚合。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-014: 演练存量移交、清理保护与回滚

- **Status**: draft
- **Depends**: TASK-012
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

- [ ] 暂停写入和领取，排空有效租约，优先匹配 Runtime 已受理事实。只迁移明确未发且有效的原目标，未知保留待核实，歧义阻断切换。重复执行及中途失败恢复不增发。
- [ ] 保护准备、交接、发送及审计保留期内未决产物。逐项比对历史导出、未读、目标键和附件版本，验证开闸前回滚、开闸后停发保全与前向修复。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行

## TASK-015: 验证真实链路故障恢复与性能对照

- **Status**: draft
- **Depends**: TASK-011, TASK-013, TASK-014
- **Source**: unified-message-delivery-completion.backend.design.md#3.5 发送、回执与恢复, unified-message-delivery-completion.frontend.design.md#4. 风险、回归与 Spec Compliance Matrix
- **Scenarios**: S-01, S-02, S-03, S-04, S-05, S-06, E-01, E-02, E-03, E-04, B-01, B-02, B-03, B-04, B-05
- **Spec-Refs**: arch/harness-arch#RULE-001, im/harness-im#RULE-015, worker/harness-worker#RULE-003, secret/harness-secret#RULE-001, test/harness-test#RULE-test-001
- **Paths**: scripts/benchmark_delivery.py, tests/message_delivery/**, tests/architecture/test_import_direction.py, tests/message_delivery/test_baseline.py, tests/message_delivery/test_delivery_integration.py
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
      "tests/architecture/test_import_direction.py"
    ],
    "timeout": 600
  }
]
```

### Description

使用 TASK-001 同一组数据与到达序列，完成端到端故障矩阵和候选性能对照。

### Checklist

- [ ] 用真实 PostgreSQL、Redis、HTTP 和可计数接收端驱动实际循环。在授租前后、渠道收到后、确认提交前终止进程，注入迟到回执、并发接管、去重失效与部分交付。核对接收次数、尝试、展示及业务执行次数。
- [ ] 独立交替多轮压测，按场景与类型比较 P50/P95/P99、吞吐、CPU、内存、连接池等待、排队与每目标 SQL/HTTP/Redis 次数。含超时漏发，复核批次请求增长和执行计划。
- [ ] 对账调用方与已删路径，记录原始样本、波动和未验证项。任一可复现退化或证据不足暂停切换。真实企微及两个网页入口按人工场景独立记录。

### Spec Delta

```json
[]
```

### Log

- [2026-12-13] created

### Verification

- 尚未执行
