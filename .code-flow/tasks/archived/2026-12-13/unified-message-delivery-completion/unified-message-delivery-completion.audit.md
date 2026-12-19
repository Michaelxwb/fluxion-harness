# 外部投递重构评估

2026-12-13，基于 932223bc 与当前工作区（含 schedule-draft-preview-ux 未提交改动）。源码审计，尚无对照压测结果。下文路径以仓库根或各部署单元的 Python 包为起点。

## 决策依据

[历史设计](../../archived/2026-11-18/execution-and-delivery/unified-artifact-delivery/unified-artifact-delivery.backend.design.md) 要求统一主动推送。[当前调度设计](../../2026-12-12/schedule-draft-preview-ux/schedule-draft-preview-ux.backend.design.md) 仍分别读取文本和附件回执。Worker main.py 同时装配 DeliveryLoop 和 TaskMessageOutboxLoop。统一 Gateway 接口已存在，实际分歧发生在请求发出前的选路和发出后的确认、重试、恢复。

| 方案 | 每条任务外部推送的服务交接 | 主要约束 |
|---|---|---|
| 保留两条路径，共享回执判定 | 直发 Worker → Gateway，附件 Worker → Runtime → Gateway | 能修正响应解析，仍需维护两套外部发送租约与恢复，作为对照 |
| 复用发件箱，把外部任务推送收敛至 Runtime | Worker → Runtime → Gateway | 首选验证。避免跨属主写，需实测纯文本与提问的额外等待，并消除逐条重复取设置 |
| Worker 在任务事务直接写 runtime.message_delivery | Runtime → Gateway | 省去交接，但绕过 Runtime 的任务、路由和附件归属校验，引入跨属主写入和发布耦合。若无独立的所有权重构依据，不采用 |

以上只计业务交接，未计权限复核、设置、附件解析和重试。现有 delivery/message_outbox.py 的 run_forever 在批内串行调用 run_once，每条调用 _platform_for 和 enqueue，批后休眠。先量化设置请求次数、空闲首条等待和积压时排队时间。优先验证同批同租户复用有效设置快照，避免跨租户复用或长期缓存。只有实测确认瓶颈才增加并发或改变唤醒机制。

## 行为边界与删除前置条件

| 入口或依赖 | 必须保留的事实与验证 |
|---|---|
| Worker application/terminal_tasks.py、task_message_outbox.py | 成功且有 OUTPUT 才进入 outbox。无附件和写入异常目前均可能进入独立推送。区分无需发送、应发送和写入失败，防止失败时改走另一条路径、遗漏附件或回滚已确认业务。覆盖 no_change 有无附件、子任务聚合、当前尝试产物及失败和取消通知 |
| Worker application/task_service.py、task_message_outbox.py | 即时任务创建时先写 TaskDelivery，附件可能按绑定身份扇出。先替换目标来源，按原行为核对每个目标集合，禁止把原单目标扩成全部绑定。定时任务使用冻结修订，NONE 无推送。发送前复核撤权 |
| Runtime application/message_delivery_registration.py、contracts/delivery.py | 当前只接收已完成 TASK 的 TASK_RESULT。按消息类型分别核对任务状态、租户、用户、Agent、路由和产物。失败通知不能放宽成功产物的准入 |
| Worker delivery/service.py、Runtime application/message_delivery_pump.py | Worker 检查 Task interaction 为 OPEN，Runtime 的人工问题只认 RUN。保留问题身份、回答绑定和实际发送前复核，覆盖排队期间回答、取消、过期。WebChat 入箱及未读去重独立保留 |
| Runtime application/attachments/tools.py | deliver_registered 根据 is_local_stream_channel 和 OUTBOUND_CHANNELS 选路。WebChat、MSSWWEB 通过 attachments/publication.py 写目标会话 ARTIFACT_CREATED，企微显式 deliver_artifact 有同步 Gateway 路径，工具需要实际送达或降级链接，不能用排队成功替代。单独核对与终态附件去重，禁止顺手改成异步回执 |
| Worker application/task_events.py、schedule_retention.py、schedule_read.py | 替换 DELIVERY 事件归属、序号、清理顺序及详情查询后才能删除表。保留历史尝试和可追溯身份 |
| packages/common/src/muad_common/task_delivery.py、Console overview_sql.py | 核对历史、详情、导出、概览的分母和失败计数。APPLIED 仅代表受理。按租户、消息、目标区分送达、降级、未知、失败与混合结果 |

## 即时对话的独立证据

- Runtime attachments/tools.py 的 _publish_to_conversation 在提交后返回，public_events.py 投影 artifact.created，run_service.py 的 _run_output_attachments 排除已显式发布的产物。聊天文件卡片与 Worker 站内结果通知是两种事实。
- Gateway api/webchat.py 复用同一下载路由。application/webchat_artifacts.py 按当前主体、目标会话、校验和与当前 Agent 授权核验，支持跨入口续聊。MSSWWEB 使用外部断言，不能套用 Console 登录态。仓库内已核实 Gateway 挂载和 Console WebChat 客户端，外部宿主实际渲染仍须实测。

## 先验证崩溃恢复

Worker delivery/service.py 的过期租约允许再次领取。Runtime application/message_delivery.py 的 message_delivery_due_statement 只选 PENDING，_apply_grant 写入 DELIVERING。delivery_lease.py 接受过期租约接管，但 tests/agent_runtime/test_message_delivery.py 的 test_epoch_fencing_and_crash_takeover 直接调用 reserve。它不能证明进程重启后泵会发现该记录。迁移 0055 已有过期租约索引。

用真实 PostgreSQL、Redis 和可计数的 HTTP 接收端，按以下断点终止进程，重启后只驱动实际循环。记录接收次数、投递行、尝试行和最终展示。先验证有无其他恢复入口。

1. 意图提交后、发送前。能证明未发才允许重试。仅有过期租约不能证明未发。
2. 渠道接收后、Gateway 写回前，以及 Gateway 返回后、Runtime ACK 提交前。分别覆盖去重键存在、过期和不可用。检查 Gateway api/delivery.py 的去重降级与 Connector outbound.py 对新 epoch 的处理。不得将旧回执缺失解释为未发送。
3. 原租约迟到回执与新持有者并发。不得覆盖更晚记录，已确认成功不得再次发送。无法确认时保留 UNKNOWN，既不自动重发也不无限停在 DELIVERING。
4. 明确连接未建立、拒绝、占位、响应损坏、矛盾封套、部分附件成功。区分可恢复未发送与未知，不能重跑业务。

## 切换与验收

先盘点各租户存量、待处理、租约中和无法核实的记录。停发并排空可确认项，在隔离副本演练一次性迁移，核对消息键、目标、尝试数、历史事件及状态。未知项禁止重放。源记录与目标无法一一对账时停止切换。单次切换写入与读取，删除失去职责的发送器，不保留双写或兼容分支。

基线与候选使用相同数据、负载、连接池和渠道延迟，分别测空闲首条、持续批量、跨租户积压、慢目标并发。按纯文本、附件、失败通知、人工问题分别记录业务提交到渠道确认的 P50/P95/P99、吞吐、SQL/HTTP 次数、连接池等待、CPU 和内存。重复运行报告波动，禁止用总均值掩盖单场景退化。功能差异、性能退化或证据不足均不切换。

通过任务 Spec Delta 对齐 Worker 的未知重试约定与 IM RULE-015。若改变数据所有权，须先给出替代校验及事务边界。当前评估不改已接受规则。
