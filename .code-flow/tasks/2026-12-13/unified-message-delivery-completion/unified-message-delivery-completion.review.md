# 统一消息与产物投递 · 需求与设计评审

2026-12-13 · 基于 `932223bc` 加当前工作区（含 `schedule-draft-preview-ux` 未提交改动）
评审范围：PRD、审计、后端设计、Console 设计、人工场景、任务拆分。

## 0. 结论

方向正确：把任务外发统一到 `task.message_outbox → runtime.message_delivery`、把回执判定收敛到
`muad_message_delivery`、把 Console 读取收敛到同一份每目标事实，和 PRD 的 FEAT-01～04 对得上。

但当前文档**还不具备直接进入实现的条件**。主要问题不是方向，而是边界没有收干净：

- 4 个阻断级问题会让某类消息直接收不到，或把“部分成功”重新发一遍。
- 6 个高风险点缺少明确落点，按现有任务拆分实现时会出现“两个任务各写一半”。
- 任务图的依赖关系与文档自己写的“同一文件串行”不一致，并行批次会撞 `run_service.py` 和词条文件。
- 刚归档的 `schedule-draft-preview-ux` 修复（企微同流收尾、时区、失败文案）没有被新任务完整纳入回归。

建议顺序：先修本文 B-01～B-04 和 H-01～H-08，再调整任务图与测试清单，最后才从 TASK-001 开始。
TASK-001 的基线可以先做，因为它不改产品代码。

## 0.1 已确认决策（2026-12-13）

- **E-02 部分成功**：按**终态失败、不整条重试**定稿。Connector 只可在同一次命令内对确定未发的
  单项做有限重试；Runtime 不再重发整条消息，用户看到分项明细。
- **API-18 / ActiveChannelDelivery / channel_delivery_pump**：**删除死路径**，同步改/删测试和指标。
- **下一步**：本轮只出评审报告，暂不修改设计、任务文档或代码。

---

## 1. 阻断级问题（必须先改设计）

### B-01 WebChat / MSSWWEB 的即时任务结果会被统一出口吞掉

**证据链**

1. `apps/agent-worker/src/muad_agent_worker/application/task_service.py` 在创建任何带
   `delivery_route` 的即时任务时调用 `enqueue_execution_delivery`，写一条 `task_delivery`。
   WebChat 的 Run 会带 `delivery_route`（`ChannelContext.external_user_id` 是平台用户 UUID），
   所以 WebChat/MSSWWEB 任务也有这条行。
2. `terminal_tasks.py` 在成功终态调用 `enqueue_task_message_outbox`；只有有附件时才进入。
   `task_message_outbox._push_routes` 对即时任务先读创建时的 `task_delivery.delivery_route_id`，
   若没有身份扇出，就 `_route_row_to_push` 原样返回该路由。**这里没有 `OUTBOUND_CHANNELS` 过滤**。
3. `enqueue_task_message_outbox` 写成功后，会把仍为 `PENDING` 的 `task_delivery` 统一置为
   `CANCELLED`，本意是“outbox 接手，避免双发”。
4. Runtime `message_delivery_registration._assert_route_owner` 只接受
   `route.channel in OUTBOUND_CHANNELS`（当前只有企微），所以这条 WebChat outbox 会被明确拒绝。
5. 结果：**WebChat/MSSWWEB 的即时任务只要有 OUTPUT，`task_delivery` 被取消、outbox 被拒，
   站内结果永远不到。** 纯文本即时任务目前靠创建时的 `task_delivery`，不走 outbox，所以暂时没事。

**设计层面的第二个问题**

后端的“业务入口精简与删除范围”写的是：

- 即时任务只冻结 `immediate_route_id`；
- 删除 `enqueue_execution_delivery` 及预建 PUSH 行；
- 由 `terminal_tasks` 一次登记。

但设计又明确保留 `delivery/service.py` 的 `_attempt_inbox`、`_inbox_blocker` 和
`task_delivery`。如果按字面删掉创建时的 `task_delivery`，**纯文本 WebChat 任务也会一起丢**，
因为 `_attempt_inbox` 没有行可消费。

**建议**

- 把“统一出口”拆成两个明确分支，不要用同一个 `task.message_outbox` 包打天下：
  - `OUTBOUND_CHANNELS`（当前企微）→ `task.message_outbox` → `runtime.message_delivery`；
  - `is_local_stream_channel(...)`（WebChat、MSSWWEB）→ `task_delivery` → Worker 站内入箱；
  - 无路由 → NONE，不产生任何投递意图。
- 旧创建行只在外部通道上删除；本地流通道保留，或由终态显式创建同类站内意图。
  设计必须写清楚“何时、由谁创建 WebChat 的 TaskDelivery”。
- `task_message_outbox._push_routes` / 新登记函数显式过滤 `OUTBOUND_CHANNELS`；
  WebChat 路由不得进入 outbox。
- 增加回归：WebChat 即时任务 + OUTPUT + `source_run_id`，断言站内通知到达且
  `task.message_outbox` 无行；MSSWWEB 同样一条。

这是当前代码就能复现的缺陷，不只是新设计问题。

### B-02 “部分成功按原身份重试”与“禁止整条重发”互相矛盾

**证据链**

- `DeliveryResponse.outcome` 只有 `DELIVERED | DEGRADED | None`，没有 `FAILED` / `PARTIAL` / `UNKNOWN`。
- Gateway 的 `_deliver_via_stream` 在 Connector 返回 `FAILED` 时直接抛
  `ARTIFACT_DELIVERY_FAILED`（多附件消息则是 `COMMON_INTERNAL_ERROR`）；它不返回分项证据。
- `DeliveryRequest` 的 payload 是冻结的整条消息（正文 + 全部附件）；`message_delivery` 重试时
  重新构造的是**同一条完整消息**。
- Connector `_message` 遇到第一个 `FAILED` 附件立即返回；它没有记录“正文和第一个附件已成功”，
  `remember_delivery` 也只冻结 `DELIVERED/DEGRADED/UNKNOWN`，不冻结部分成功。
- 因此一旦 Runtime 把这条失败当作 `NOT_SENT` 重试，正文和已成功附件会被**再发一遍**。
  E-02 的“已收到的正文和首个文件不重复”无法保证。

**为什么设计没有解决**

设计写了“已部分成功禁止整条重试”“后续单项仅在可证明未发且仍持有发送资格时原位重试”，
但 `message_delivery` 只有一条 payload 和一条状态，没有“剩余分项”状态。要让 Runtime 只重试
未发送的分项，必须新增分项意图/状态；设计没有给出这个数据模型。

**建议（选一个，写进设计）**

1. **推荐**：部分成功是 `message_delivery` 的终态失败/未知，**不是可自动重试的未发送**。
   Connector 可以在同一次命令内对“确定未发”的单个分项做有限重试；一旦返回分项结果，
   Runtime 不再整条重试。用户看到分项明细；未收到的文件由用户重新发起，或用新的消息身份重发。
2. 如果确实要自动补发缺项：为每个分项建立独立意图/状态，或给 `message_delivery` 增加
   “已确认分项 + 剩余分项”的条件更新；重试请求只携带剩余分项。这需要新契约和迁移，不能靠
   `attempt.result_json` 展示字段实现。

同时：

- 明确 `DeliveryResponse` 的失败形态：`accepted=false`、`delivered=false`、`outcome=FAILED/UNKNOWN`
  加 `parts`，而不是靠异常表达“部分失败”。
- 明确 `FAILED`（确定失败）与 `NOT_SENT`（确定未发、可重试）的区别；当前
  `GatewayDeliveryClient._error_from` 会把 `ARTIFACT_DELIVERY_FAILED` 映射成
  `DeliveryNotSentError`，于是 Runtime 会重试整条。这是 B-02 的直接触发点。

### B-03 仍存在第二条外部发送实现，且不在删除范围内

**证据链**

- `apps/agent-runtime/src/muad_agent_runtime/application/channel_delivery_pump.py`
  是另一套 `reserve → send → ack` 循环，针对 `runtime.channel_notification`。
- `apps/agent-runtime/src/muad_agent_runtime/api/channel_delivery.py` 暴露
  `/internal/channel-notifications/*`（API-18）。
- `apps/im-gateway/src/muad_im_gateway/application/channel_delivery.py` 的
  `ActiveChannelDelivery` 直接调用适配器 `send_active`，使用 API-18 的 lease。
- `InboundPipeline` 构造了 `self._channel_delivery`，但当前代码**没有任何调用点**；
  Gateway `runtime_client.reserve_delivery/ack_delivery` 也只被这个死类使用。
- 设计与审计都没有提这套路径，任务路径也没有包含 `channel_delivery*.py`、
  `ActiveChannelDelivery`、`runtime_client.py` 或相关测试。

**影响**

- 与“Runtime 是企微持久推送唯一发起者”“每项通用规则只有一个实现”直接冲突；
- 未来任何人把它接回 `inbound`，就会出现第二条发送路径，绕过 Connector 的原子占位和
  `/internal/deliveries` 的分项回执；
- 现有测试 `tests/agent_runtime/test_capacity_webchat_delivery_reservation.py`、
  `tests/gateway/test_capacity_webchat_gateway_delivery.py`、
  `tests/gateway/test_waiting_resume.py`、`tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py`
  仍在保护这套死代码，删除时会一起红。

**建议**

- 明确二选一：
  - 删除 API-18、`channel_delivery_pump.py`、Gateway `ActiveChannelDelivery` 及无用
    `runtime_client` 方法；同步改/删上述测试和指标；
  - 或把它列为本次范围外，并写清“不得接线”的架构约束和测试。
- 按 NFR-ARCH-01，建议删除。`DeliveryPumpPolicy` 仍在 `channel_delivery_pump.py`，
  删除前需迁到 `message_delivery_pump.py` 或独立模块。

### B-04 显式文件交付的 `file_only` / `artifact` 形态无法穿过 `message_delivery`

**证据链**

- `attachments/tools.py` 的 `_deliver_via_gateway` 直接构造 `DeliveryRequest`，并设置
  `file_only = source in ExportArtifactSource`，消息类型按 `artifact_kind` 选 `image` / `artifact`。
- 设计要把显式工具改成“先登记，再由同一个 reserve → send → ack 函数立即尝试”，
  同时要求“保持 file_only、图片、真实降级链接”。
- 但 `MessageDeliveryPayload` / `MessageDeliveryPayloadInput` 只有 `text` 和
  `attachments`；`message_delivery_pump._delivery_message` 对附件只会构造
  `type="message"`，`GatewayMessageDeliverySender` 构造 `DeliveryRequest` 时**不设置 `file_only`**。
- 结果是：导出类产物被登记进 `message_delivery` 后，`file_only` 丢失，Gateway/Connector 可以把它
  降级成取件链接，违反 `im/harness-im RULE-021`。

**建议**

- 在 `MessageDeliveryPayloadInput` / `MessageDeliveryPayload` / `DeliveryRequest` 之间明确
  传递 `file_only`（布尔）和单件形态（`image` / `artifact`）；或者为显式工具保留一个受控的
  `DeliveryMessage` 快照，而不是只存 `AttachmentRef` 列表。
- 在 TASK-003 / TASK-009 增加契约与回归：导出产物 `file_only=true` 时，渠道不能直传必须
  返回失败并保留文件；不得返回 `DEGRADED`。
- 明确 `message_delivery` 的 payload 是“业务快照”，不是发送体；发送体由宿主按 kind 重建。
  这个边界现在没有写清。

---

## 2. 高风险点（实现前必须定稿）

### H-01 Worker outbox 没有“提交后唤醒”的实现来源

设计写“单条到达立即交接，不等凑批，提交后唤醒，轮询仅补漏”。但：

- Runtime 有 `message_delivery_wake`（同进程 `asyncio` hub），Worker 没有对应的 outbox wake；
- `TaskMessageOutboxLoop.run_forever` 只有固定 `asyncio.sleep(delivery_poll_interval_sec)`；
- 任务终态提交在某个 Worker 副本，outbox 循环可能在另一个副本；没有 Redis/PG hint。

**建议**

- 要么在 Worker 增加跨副本的 wake hint（沿用 `RULE-worker-001` 的“Redis 仅 wake-up/cancel hint”
  口径），要么删除“提交后唤醒”的承诺，明确“空闲首条最多等待一个 poll 周期”，并把该等待
  计入 NFR-PERF 基线。
- 不要在 TASK-001 基线没测出 idle 首条瓶颈前，先假设需要 batch/wake。审计自己也写了
  “只有实测确认瓶颈才增加并发或改变唤醒机制”。

### H-02 批量 API-01 的事务、单项结果和配置边界未定义

设计要求：

- 合法批次逐项判定，坏项不得拖累其他项；
- 提交后才返回已受理；
- 缺项、错键、重复项、事务未确认都不能标 APPLIED；
- 总字节和条数有上限。

但没有回答：

- 一个批次里 A 合法、B 非法时，A 是否提交？如果提交，返回体是 207 式混合结果；如果整体回滚，
  则“坏项不得拖累其他项”不成立。需要逐项 savepoint + 批级汇总，或明确“整批原子”。
- 每项返回 `delivery_id/status/message_key/target_key`；Worker 如何把结果与 outbox 行按
  `(message_key,target_key)` 关联？设计说“按消息键和目标键”，但 `task.message_outbox` 的唯一键
  还包含 `task_id`，需要明确三元组。
- 批大小/字节上限的配置所有者是谁？`SharedSettings` 只有 `delivery_batch_size`，没有字节上限；
  TASK-007 Paths 没有 `packages/common/settings.py` 或 `config/`。
- 请求体里 `tenant_id` 与 `X-Tenant-Id` 的一致性、每项 owner 是否必须同租户，需要写死。

**建议**：在 TASK-007 前补一段“批次事务与响应契约”，包括逐项提交语义、关联三元组、
配置键所有者、超限行为（整批拒绝还是截断）。

### H-03 相同键不同内容的冲突校验没有实现，也没有明确任务

`enqueue_message_delivery` 现在是：

```python
pg_insert(...).on_conflict_do_nothing(...)
row = select(... where tenant/key/target)
```

它不比较 owner、route、payload、kind。设计 §3.3 要求“键与 owner、目标或冻结内容冲突显式拒绝，
不覆盖历史”，但没有任何任务明确实现这个比较，也没有测试。

**建议**

- 在 TASK-007 的“缺项、重复、错键、冲突”检查中写明不可变字段清单：
  `owner_type/owner_id`、`kind`、`target_key`、route 不可变部分、附件 `(artifact_id, checksum)`
  与状态/错误码；正文、临时链接、租约不参与。
- 同键不同不可变字段返回 `COMMON_CONFLICT`，不得覆盖历史；批量中重复项也按冲突处理。
- 增加契约/集成测试：同键换目标、换 owner、换附件校验和、换正文。

### H-04 Task 提问的契约、登记分支和泵校验没有明确落点

设计/TASK-007 提到 HUMAN_QUESTION，但当前：

- `MessageDeliveryEnqueueRequest.kind` 固定 `TASK_RESULT`，没有 `HUMAN_QUESTION` 的合法位置
  （`owner_type` 固定 `TASK` 本身可以复用）；
- `_task_owner` 只接受 `status == COMPLETED`；提问发生在任务等待中，会被直接拒绝；
- `MessageDeliveryPump._human_question_open` 只支持 `owner_type == "RUN"`，Task 提问会被判
  `HUMAN_QUESTION_CLOSED` 并 FAILED；
- `_delivery_message` 能生成 `type="question"`，但 `GatewayMessageDeliverySender` 需要从
  `intent.owner_id` 取 `task_id`（设计已说），当前仍靠 `_task_id_of(message_key)`，
  `human:` 键取不到 task_id。

**建议**

- 在 TASK-007 明确：`kind=HUMAN_QUESTION`、`owner_id=execution_id`、`message_key=human:{interaction_id}`；
  registration 按 kind 分支校验任务状态、交互 OPEN、owner/agent、PUSH 路由和截止时间；
  pump 的 `_human_question_open` 增加 TASK 分支；`DeliveryRequest.task_id` 使用 `intent.owner_id`。
- 迁移 `task.message_outbox.kind` 的 CHECK；补回答、取消、过期、撤权四类测试。
- 否则 Task 提问要么登记不进去，要么一进泵就被判关闭。

### H-05 即时任务无路由在 read model 会显示 UNKNOWN，而不是 NOT_PUSHED

`delivery_summary` 只把 `delivery_intent == "NONE"` 识别为 NOT_PUSHED。即时任务没有
`schedule_revision_id`，`delivery_intent` 为空；无路由时也没有 outbox/TaskDelivery 行，
`delivery_summary` 会返回 `UNKNOWN`。前端就会把“明确不推送”显示成“送达未知”。

**建议**

- 在 TASK-012 的读取行中显式派生 `delivery_intent`：
  - 有 revision：读 revision；
  - 无 revision 且 `immediate_route_id IS NULL`：NONE；
  - 无 revision 且有 `immediate_route_id`：PUSH。
- 增加测试：即时任务完成、无路由、无 OUTPUT → `NOT_PUSHED`；有 route 但未发 → PENDING。
- 这条和 B-01 一起改，否则 WebChat/无路由的展示会同时错。

### H-06 Spec Delta 不会自动修正 Conventions，且新规则缺少 ✅/❌ 示例

TASK-005 / TASK-008 的 Spec Delta 只更新 `RULE-015` / `RULE-003`，但当前 Conventions 仍写着：

- Worker：“`task_delivery` 是投递唯一状态源”“Final Delivery 与 Human 问题共表”
  “解析不了按可重试失败退避重投”；
- IM：“发送失败释放占位”。

这些会和新规则直接冲突。`code-flow task archive` 只应用 Spec Delta、移动需求，不会自动改
Conventions；任务里的“归档时核对”是人工动作，没有机制保证。

另外，项目要求新增/修改规范用 ✅/❌ 对照示例写进 `## Conventions`；TASK-005 / TASK-008 的
新规则文本只有陈述，没有示例。

**建议**

- 在 TASK-005 / TASK-008 增加明确的 Conventions 修改段落和 diff 文本（或确认 Code Flow 的
  Delta 是否支持 conventions 字段；不支持就写“手工编辑 + Applied Deltas 记录”）。
- 把两个任务的规则示例补成 ✅/❌，例如：
  - ✅ 明确未派发才释放持久占位；❌ 读超时或去重键丢失后直接放行。
  - ✅ 交接受理与渠道送达分开记录；❌ 把 APPLIED 当送达。

### H-07 分项证据从 Connector 到 Gateway 再到 Runtime 的契约没有定义

设计说“将有界分项结果从 CommandResult 经 DeliveryResponse 传至 attempt.result_json”，但：

- `DeliveryResponse` 没有 `parts` 字段；
- `DeliveryOutcome` 只有 DELIVERED/DEGRADED；
- `Gateway _result` 目前只返回 accepted/delivered/outcome/fallback_url；
- `MessageDeliveryAttempt.result_json` 是 JSONB，可以放 parts，但没有 schema；
- 前端 `DeliveryItem.parts` 需要 `kind/ordinal/status`，但没有定义 `parts` 的线格式和上限。

**建议**

- 在 TASK-003 定义唯一的 `DeliveryPart` 契约：`kind`、`ordinal`、`status`、可选 `reason_code`；
  有界数量；不包含签名地址、存储键、外部用户 ID。
- `DeliveryResponse` 增加 `parts`，`CommandResult` 增加 `parts`，`Gateway` 在成功和明确失败
  两种响应里都填充；`attempt.result_json` 直接保存该结构。
- 明确“部分未知”与“部分失败”的顶层 `outcome`；不要让 Runtime 只能靠异常猜。

### H-08 PREPARING 恢复的消费者、限流和清理归属未定

设计要求构造失败时保留 `PREPARING` 恢复事实，由“同一个消费者”按租户限量重建。但：

- TASK-007 描述是“批量交接并复核任务与提问归属”，没有提到 PREPARING 重建；
- TASK-008 描述是“终态登记”，只在 Checklist 里提了一句“准备异常可按原目标重建”；
- 没有说明重建的频率、每租户上限、失败次数、告警指标、与 PENDING 共用到期索引的具体谓词；
- `task.message_outbox` 的 CHECK 和 due index 目前只覆盖 `PENDING`。

**建议**

- 明确 PREPARING 由 Worker outbox loop 消费，使用同一租约/到期索引；每租户每轮上限由设置
  或常量定义；重建失败计数、告警、最终 FAILED 规则写清。
- TASK-004 同步修改模型/迁移的 CHECK 与 partial index；TASK-014 同步保留。
- 增加测试：构造失败、重建成功、重建再次失败、无可信目标、幂等。

### H-09 `_run_output_attachments` 改成按 `(artifact_id, checksum)` 排除，前提不成立

当前 `Artifact` 的版本是**新行**：`Artifact.id` 是行主键，`logical_file_id` 才是逻辑文件，
`version` 单调递增，字节不可变。`_run_output_attachments` 按 `artifact_id` 排除已发布版本，
已经能区分“旧版已发布、新版再挂载”。设计说的“现有排除集合只看 artifact_id，改为按
`(artifact_id, checksum)`”需要先给出真实失败样本；否则只是增加复杂度和一次 payload 读取。

如果真实问题是“发布到其他会话的事件导致本会话终态不再挂载该文件”，checksum 也修不了；
需要按目标会话和 event 的 `source_event_id` 判断。

**建议**

- 先写一个会失败的测试，证明当前 `artifact_id` 排除会错；再决定是否改。
- 如果改，明确旧发布事件缺 checksum 时的回退（保留 artifact_id 抑制）并加测试。
- 不要在没有复现的情况下改这段核心去重逻辑。

---

## 3. 任务图与测试清单问题

### 3.1 同一文件并行冲突

任务文档开头写“涉及同一文件的改动串行合入，尤其 `run_service.py` 的登记与网页投影”，
但依赖图没有体现：

- `TASK-009` 和 `TASK-010` 都修改
  `apps/agent-runtime/src/muad_agent_runtime/application/run_service.py`；
- `TASK-009` 依赖 `TASK-007`，`TASK-010` 只依赖 `TASK-001`，两者可以在同一批并行；
- `TASK-002` 的 Paths 是 `apps/agent-runtime/.../application/**`，也可能碰到 `run_service.py`。

**建议**：让 `TASK-010` 依赖 `TASK-009`（或反过来），并把 `tests/agent_runtime/test_run_service.py`
加入 TASK-010 的声明测试；`TASK-002` 的 Paths 收窄到 identity 实际涉及的文件。

- `TASK-011` 和 `TASK-013` 都修改 `apps/console-platform/frontend/src/locales/*.json`，
  但两者没有依赖关系（TASK-011 依赖 TASK-010，TASK-013 依赖 TASK-012）。
  **建议**让 TASK-013 依赖 TASK-011，或抽一个共享词条任务。

### 3.2 缺失的现有回归

这些测试直接覆盖本次要改的行为，但不在任何任务的 Tests 里：

| 测试 | 为什么必须跑 |
|---|---|
| `tests/gateway/test_wecom_adapter.py` | TASK-005 改企微适配器/同流收尾，刚归档的 24 条回归 |
| `tests/agent_worker/test_capacity_webchat_worker_notifications.py` | TASK-008 改 Worker 站内入箱，覆盖 WebChat 最终结果 |
| `tests/agent_runtime/test_webchat_task_artifact_delivery.py` | TASK-009/010 改显式文件交付与 WebChat 下载 |
| `tests/agent_runtime/test_capacity_webchat_delivery_reservation.py` | 如果删除 API-18，必须同步删/改 |
| `tests/gateway/test_capacity_webchat_gateway_delivery.py` | 同上 |
| `tests/gateway/test_waiting_resume.py` | 使用 `ActiveChannelDelivery` |
| `tests/architecture/test_capacity_webchat_runtime_gateway_metrics.py` | 引用 `channel_delivery_pump.py` / API-18 |
| `tests/agent_runtime/test_human_question_single_delivery.py` | TASK-006/007 改问题泵校验与登记 |

### 3.3 缺失的 Paths

- `apps/agent-runtime/src/muad_agent_runtime/api/channel_delivery.py`
- `apps/agent-runtime/src/muad_agent_runtime/application/channel_delivery*.py`
- `apps/im-gateway/src/muad_im_gateway/application/channel_delivery.py`
- `apps/im-gateway/src/muad_im_gateway/application/runtime_client.py`
- `packages/common/src/muad_common/settings.py`（如果新增批字节/条数配置）
- 对应的测试与指标文件
- `tests/agent_worker/test_capacity_webchat_worker_notifications.py`
- `tests/agent_runtime/test_webchat_task_artifact_delivery.py`

### 3.4 测试命令的其它缺口

- `TASK-005` 修改 `channels/wecom/**`，却只跑 Gateway/Connector 通用测试，不跑企微适配器测试。
- `TASK-008` 删除 Worker 外发/改站内入箱，不跑 WebChat 入箱集成测试。
- `TASK-009` 改显式文件交付，不跑 WebChat 显式产物测试。
- `TASK-012` 改 `delivery_summary`，建议补 `test_execution_export_render.py` 或 e02/e03。
- `TASK-015` 若删除死路径，需把架构指标测试和死路径扫描加入声明测试。

---

## 4. 其它设计细节

1. **`FINAL_MESSAGES_SQL` 状态优先级反了**：现在是 `COALESCE(m.status, o.status)`，
   outbox 的 `PENDING` 会盖住 Runtime 的 `DELIVERED`。设计说“渠道事实优先于交接”，
   应改成 Runtime 事实优先，再回退 outbox；并补“outbox PENDING + Runtime DELIVERED”
   “outbox APPLIED + Runtime PENDING”两组测试。
2. **`task_delivery` 的 WebChat 行仍叫 `PUSH`**：设计保留它做站内入箱，但没有定义新的
   `delivery_kind` 或在文档中解释命名；不要让实现者误以为它也要删。
3. **正文/语言的冻结语义**：`task.message_outbox` 现在冻结 `_result_text`；新设计若把
   failure/cancel 的本地化文案也在终态冻结，平台默认语言在重试期间变化时不会重渲染。
   设计说“保留语言”，需要明确是“冻结当时语言”还是“发送时按当前 locale 重渲染”。
4. **租户公平性**：TASK-007 写“复用现有租户公平游标”，但现有的游标在
   `delivery/service.py`（TASK-008 会缩小/删除），`TaskMessageOutboxLoop._claim` 目前没有公平游标。
   需要明确新建在 `message_outbox.py`，而不是“复用”。
5. **保留清理的跨 Owner 读**：设计说 Worker 保护“Runtime 尚在排队的记录”；如果
   `schedule_retention.py` 直接读 `runtime.message_delivery`，需要说明这是受控只读，
   并保持 `persistence/harness-data RULE-001` 的 owner 边界。
6. **概览含提问、详情只计 final**：两处口径不同是合理的，但设计需要写清楚“概览失败数”
   是否包含已取消/已回答的提问，以及是否只计真正 FAILED 的提问，避免 S-04 对账歧义。
7. **`task.message_outbox` 的 `kind` 目前是自由 String**：新增 HUMAN_QUESTION 后建议加
   CHECK，并同步 `MessageDeliveryEnqueueRequest.kind` 的 Literal，避免线上出现未知 kind。
8. **新增包 `dispatch.py` 的必要性**：`identity/receipts/summary` 被多个应用使用，独立包合理；
   `dispatch.py` 的两个调用方（后台泵、显式工具）都在 Runtime，放进包会引入额外的端口抽象和
   打包面。建议先确认是否真的需要跨应用复用 dispatch；如果只有 Runtime 用，放在
   `muad_agent_runtime.application` 更小、更容易测试。

---

## 5. 规范与验收

### 5.1 Spec Delta 文本核对

- TASK-005 的 `before` 与当前 `im/harness-im RULE-015` 文本一致；TASK-008 的 `before` 与
  `worker/harness-worker RULE-003` 文本一致。这两个 Delta 本身可以应用。
- 但 Conventions 的冲突（H-06）不会随 Delta 自动修正；新规则也缺少 ✅/❌ 示例。
- 建议在 TASK-005/008 的 Checklist 里把“核对 Conventions”改成“提交具体替换文本 + 记录”，
  不要让归档阶段才发现。

### 5.2 场景覆盖

S-01～S-06、E-01～E-04、B-01～B-05 与设计条目基本对得上，覆盖了正文、附件、提问、失败/取消、
WebChat/MSSWWWeb、部分成功、重启、存量切换和权限。缺口：

- 没有“WebChat 即时任务带 OUTPUT 的站内结果”场景（B-01 的回归）；建议在 S-03 或 S-05 加一步。
- 没有“部分成功后 Runtime 不再整条重试”的可观测步骤（E-02 目前只说显示失败/未知，没校验
  Runtime `attempt_count` 不增长、同键不重发）。建议在 E-02 增加“记录 attempt_count / 实际收件次数”。
- 没有“即时任务无路由显示 NOT_PUSHED”的步骤；B-01 可覆盖。
- 没有“删除死路径后 API-18 不可用”的验证；如果删除，加一条启动/路由检查。

### 5.3 NFR-PERF 与流程

- 审计说“只有实测确认瓶颈才增加并发或改变唤醒机制”，设计却已经把 batch + wake 当成前提。
  建议 TASK-007 先读 TASK-001 的基线：如果 idle 首条/持续负载没有可复现退化，保留逐条交接、
  先统一回执与恢复，也是满足 PRD 的更小改动。至少要在设计里写清“batch 是为哪个基线瓶颈准备的”。
- TASK-001 的基线必须包含 `task.message_outbox` 承接纯文本后的路径、显式工具、WebChat 站内
  入箱和失败/取消；当前 checklist 基本覆盖，但测试命令只有 `test_baseline.py`，需要确认它会
  调用真实压测设施，而不是只做单测断言。
- NFR-PERF 的“相同送达量和正确性”要包含部分成功和 UNKNOWN；否则只比成功样本会掩盖漏发。

---

## 6. 建议的修订顺序

1. **先改设计（不写代码）**
   - B-01 通道分支：外部 outbox / 本地流 TaskDelivery / NONE。
   - B-02 部分成功终态与不可整条重试。
   - B-03 删除或冻结 API-18 / ActiveChannelDelivery / channel_delivery_pump。
   - B-04 `file_only` 与显式件形态的 payload 契约。
   - H-01～H-08 的决策落点。
2. **再改任务图**
   - TASK-010 依赖 TASK-009（或反向），TASK-013 依赖 TASK-011。
   - 收窄 TASK-002 的 `application/**` glob。
   - 把缺失的 Paths / 现有回归补进对应 TASK。
3. **再补契约与测试**
   - `DeliveryPart` / `parts` / `outcome` / `file_only` / `HUMAN_QUESTION`。
   - 批次事务与冲突规则。
   - WebChat 即时任务带 OUTPUT、部分成功不重发、无路由 NOT_PUSHED。
4. **最后开工**
   - TASK-001 基线可以先跑；TASK-002 之前必须完成 1～3。

---

## 7. 进入实现前的检查清单

- [ ] WebChat/MSSWWEB 即时任务（文本、附件、失败、取消）的站内结果路径有明确归属和回归。
- [ ] 外部 outbox 只接受 `OUTBOUND_CHANNELS`；WebChat 路由不会写 outbox。
- [ ] 部分成功是终态还是可补发，只有一个答案；Runtime 不会整条重发。
- [ ] `DeliveryResponse` 能表达 DELIVERED / DEGRADED / FAILED / UNKNOWN / PARTIAL + parts。
- [ ] `file_only`、图片、单件产物形态能穿过 `message_delivery`。
- [ ] Task 提问的 kind/owner/status/OPEN/deadline 校验在 registration 和 pump 都有落点。
- [ ] 批次事务、逐项结果、关联三元组、配置上限写死。
- [ ] 相同键不同内容的冲突规则和测试写死。
- [ ] PREPARING 的消费者、限流、索引、清理、告警写死。
- [ ] Worker outbox 的唤醒机制或轮询延迟被明确接受并纳入基线。
- [ ] 死路径（API-18 / ActiveChannelDelivery / channel_delivery_pump）删除或明确冻结。
- [ ] Conventions 的具体替换文本和 ✅/❌ 示例已准备。
- [ ] 任务图不再有 `run_service.py` / locales 并行编辑冲突。
- [ ] 新增测试文件与现有回归（企微适配器、WebChat 入箱、显式产物）进入声明测试。
