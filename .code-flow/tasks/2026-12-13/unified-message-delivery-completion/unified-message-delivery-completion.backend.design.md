---
design_template: full
---

# 统一消息与产物投递 · 后端设计

## 1. 文档控制

2026-12-13 · 设计评审稿 · [PRD](unified-message-delivery-completion.prd.md) · [代码审计](unified-message-delivery-completion.audit.md) · [前端设计](unified-message-delivery-completion.frontend.design.md) · [人工场景](unified-message-delivery-completion.scenarios.md)

基线为 932223bc 加工作区变更。下文文件相对各应用 Python 包、packages 下相应包。现状可按函数定位，目标行为待实现和对照测试。PRD 的架构与性能要求同时成立才允许切换。

## 2. 需求与验收边界

US-01 要求按原授权对象送达，保留正文、附件顺序、语言、提问时效、显式取件反馈和站内未读语义。US-02 要求单个目标可追溯，概览与明细可对账。US-03 要求接入业务只提供业务事实。通道握手、进度、流增量继续由适配器负责。本次不改变调度、执行重试或用户授权策略。

验收同时比较实际收件记录、用户界面和租户内持久事实。隔离 PostgreSQL、Redis、真实 HTTP 与可计数渠道用于故障实验。真实构建、企微、WebChat 和 MSSWWeb 由人工验收。不能将入队或任务完成当成送达。

## 3. 技术设计

### 3.1 方案选择

采用现有 task.message_outbox 转交 runtime.message_delivery，Runtime 是企微持久推送唯一发起者。沿用 Gateway 和 Connector。对比另两种方案，单独抽 HTTP 客户端仍留下两套外发重试，Worker 跨库表写 Runtime 会绕过 message_delivery_registration 的所有者验证。保留同属主事务、批量交接和提交后唤醒，性能为待验证假设。若实测仍有退化，退回设计评审，不引入直发后门。

现状 Worker main.py 并行装配 DeliveryLoop 和 TaskMessageOutboxLoop。terminal_tasks.py 在附件发件箱未写入时转入 _enqueue_push_delivery，包括写入异常。delivery/message_outbox.py 批内串行 run_once，每条读取平台快照并调用 Runtime。迁移必须同时拆掉异常直发、按条取设置和双重轮询带来的等待。

#### 独立交付包与宿主边界（US-03、NFR-ARCH-01）

新增 Python 工作区包 `packages/message-delivery/src/muad_message_delivery/`，发行名 `muad-message-delivery`。Runtime 装配并运行唯一的持久外发循环。Worker、Gateway、Connector 和 Console 后端在各自进程内直接调用所需规则。包调用不增加网络跳数、队列、进程或数据库。依赖方向为应用 → muad_message_delivery → muad_contracts，包内只依赖标准库与契约包。

| 包内文件 | 唯一职责 | 现有实现与接入点 |
|---|---|---|
| `identity.py` | 生成 Run、任务、提问和显式交付的稳定消息键 | 迁入 Runtime message_delivery.py 的键构造函数，替换 Worker task_message_outbox.py 等处手拼键。目标键继续直接用 muad_contracts.delivery_target_key，线格式校验留在 contracts |
| `receipts.py` | 判断封套与分项证据是否一致，归并正文和附件结果，区分未发、未知、失败、送达和实际降级 | Runtime gateway_delivery_client.py 负责 HTTP 与传输异常分类，提交状态码及响应数据给包判定。Gateway 和 Connector 在返回各自结果前共用分项判定 |
| `dispatch.py` | 执行单次领取、资格复核、续租、限时发送和确认，依据证据与预算决定重试或终止，裁决过期与迟到确认 | 从 MessageDeliveryPump 提取单次执行逻辑及其使用的类型化端口。后台泵与显式工具调用同一个入口。Runtime 的 reserve、ack 和过期扫描在行锁内应用同一套状态转换 |
| `summary.py` | 将每目标交付事实转换为 TargetStatus、DeliveryItem 和 DeliverySummary | 迁入 muad_contracts.task_delivery 的 target_status、delivery_summary。Worker schedule_read.py 和 Console execution_export_view.py 直接使用。业务结果解析 business_status 留在原模块 |

**接入示例。** Worker 在终态事务内按业务条件选择收件人、生成正文和引用，调用 identity 取得消息键，按目标写 outbox。Runtime 批量受理后将持久行转换成投递意图。dispatch 通过现有 reserve、renew、ack 和 send 端口执行，发送前由宿主按意图复核授权与问题时效。包只接收类型化数据、有效策略和端口，宿主注入数据库时钟产生的时间与租约代次。发请求前释放数据库事务，确认时重新校验代次。显式工具直接等待该入口的实际结论。

**应用保留的职责。** Runtime 持有 SQLAlchemy 模型、登记与事务、租户配置、并发调度、唤醒、指标和 Gateway 客户端。Worker 持有任务事务、批量交接和站内入箱。受理重放与渠道重发分别按 API-01、API-02 裁决。Gateway、Connector 持有各自的授权、去重存储和协议适配。WebChat 与 MSSWWeb 的会话发布和取件仍由会话属主执行。muad_common.task_delivery 保留参数化查询，包内不加载 ORM、HTTP 客户端或应用配置。

**安装与切换。** 根 pyproject.toml 登记 workspace 成员、依赖和 sources，直接使用方在各自 pyproject.toml 声明依赖，随包提供 py.typed 并更新 uv.lock。按应用核验冻结安装与两套镜像构建入口。迁移调用方、测试夹具和导入后删除原实现及旧导出，禁止通过 contracts 反向导入新包。保留现有线上键值与历史数据格式，通过固定样本逐字比对。

### 3.2 职责与选路

```mermaid
flowchart LR
  T[Worker 业务事务] --> O[task.message_outbox]
  O -->|同租户批量受理| M[runtime.message_delivery]
  R[即时对话 Run] --> D{当前入口能力}
  D -->|企微主动推送| M
  D -->|WebChat 与 MSSWWeb| L[目标会话持久事件与终态附件]
  L --> H[Gateway 网页实时流与历史]
  H --> V[网页会话文件卡片]
  V -->|用户查看或下载| A[Gateway 按会话授权取件]
  M --> P[Runtime 调用 muad_message_delivery.dispatch]
  P --> G[Gateway 企微推送仲裁]
  G --> C[Connector 企微发送]
  T -->|后台任务站内结果| W[网页持久收件箱]
```

在 Worker application/task_message_outbox.py 集中产生按目标冻结的意图。业务入口只传受信执行、终态结果或交互行。把目标选择、内容生成、插入拆为独立函数。复用 delivery/messages.py 的本地化与脱敏、task_outputs.py 的产物选择和 contracts.delivery.delivery_target_key。禁止应用各自拼哈希、解析 HTTP 成功或推断重试。

| 入口 | 决策与需保持的差异 |
|---|---|
| 即时任务 | task_service.py 创建时将原 route_id 固定到 TaskExecution 新的可空 immediate_route_id，使用同 schema 外键。无创建路由不推送。原独立正文、失败及取消使用原路由。原成功 OUTPUT 场景保留 _identity_push_routes 按用户和 Agent 选取的已授权目标、去重及原有无候选处理。不得把附件扇出应用到单目标正文。先固定目标集，再走同一出口。 |
| 定时任务 | 仅从执行所属修订读取意图和路由。NONE 不建主动记录。PUSH 单目标失效须记录失败并复用 flag_schedule_attention，禁用其他绑定补位。子任务不单发，父任务只聚合直接子任务允许的交付物。 |
| 终态 | terminal_tasks.py 在成功 CAS 的事务中冻结消息。成功有 OUTPUT 复用当前顺序、上限、版本、正文提取。no_change 有附件只发文件，纯静默不发。无 OUTPUT 时保留原 result_artifact_id 单文件、图片及确定消失时文本降级语义，解析暂时失败可重试准备。其余正文、失败与取消使用原目录和原通知条件。核对所有取消、过期和后台清理的直接状态更新，保证每个应通知终态都到达同一函数。 |
| Task 提问 | worker/service.py 创建 TaskHumanInteraction 并 flush 后同事务登记。保持 _pending_question_query 原有的定时 PUSH、外部渠道限制。用 human:{interaction_id} 单独标识每次提问，保留 build_human_question_message 的提示和原回答入口。无权、失效、已回答或过期不发送。 |
| 网页后台任务结果 | 保留 delivery/service.py 的 _attempt_inbox、_inbox_blocker、结果发布顺序与 persisted 确认。原先入站内收件箱的场景继续用 task_delivery 及 attempt，只允许站内目标。显式绑定外发与站内入箱按原选择分别验证，不能因来源为网页一律取消推送。 |
| 企微 Run | 保留终态、问题、预览及显式工具的可见行为。attachments/tools.py 的 _deliver_via_gateway 当前直接请求网关。改为先登记 ARTIFACT，再由同一个 reserve → send → ack 函数立即尝试。与后台泵争同一租约，未获租时只等待已有结果至原调用期限，超时返回未确认。保持 file_only、图片、真实降级链接及 _publish_explicit_delivery 的成功条件。已登记的显式交付沿用现有终态去重，不因工具等待超时新建键。 |

写入约束：删除 outbox 异常后转直发的分支。业务已完成时，构造失败在保存点外保留可恢复的投递准备事实（复用 task.message_outbox，标为 PREPARING，记录原目标和业务引用，由同一个消费者在交接前按租户限量重建，幂等键排重）。PREPARING 与 PENDING 共用到期索引和清理保护，准备成功原行转 PENDING。无可信目标时禁止重新发现收件人，登记明确的准备失败事件并告警。若连终态与恢复依据都无法提交，按原事务失败恢复，不允许静默成功或重新执行已提交业务。区分明确静默与准备失败。一次事务内先批量准备目标再集中插入，不逐目标联网。

#### 业务入口精简与删除范围（US-03）

| 入口 | 精简后的业务调用 | 随切换删除的逻辑 |
|---|---|---|
| Worker 创建即时任务 | task_service.py 在创建行时保存已解析的 immediate_route_id，重放创建沿用原值 | 删除 enqueue_execution_delivery 及预建 PUSH 行。task_message_outbox._push_routes 直接读取创建路由，删除反查 PENDING 行和附件接手后作废占位的更新 |
| Worker 提交终态 | terminal_tasks.py 在终态 CAS 成功后，向 enqueue_task_message_outbox 一次传入任务、终态结果与时间。由该模块处理静默、准备失败和按目标登记 | 删除 outbox_written 布尔分流、外层重复的 no_change 判断及 _enqueue_push_delivery。保留独立的 JOIN、站内结果发布和有效结果记忆 |
| Worker 人工提问 | 交互创建事务直接提交问题引用。将原 _pending_question_query 的资格条件用于登记及发送前复核 | 删除 _enqueue_human_questions 轮询补建、_question_request 和外部发送分支。单文件解析、文案与撤权告警迁至对应准备或结算入口后删除重复实现 |
| Runtime 终态、问题与预览 | channel_notifications.py、run_service.py、schedule_draft_events.py 沿用 enqueue_message_delivery，由登记函数从受信 route 派生 target_key，业务方只指定消息身份依据、内容和目标 | 删除本地登记调用重复传入的 target_key。API-01 仍须将请求声明的键与受信路由计算结果比对，保留草稿授权和来源校验 |

旧创建路径同时写 DELIVERY/ENQUEUED 事件。迁移后新任务的创建记录只说明目标已选定，实际入队时间取首次成功登记的 outbox 事实。历史事件沿原归属读取，导出不得把创建和入队重复计算。尚未终态的任务不能因缺少旧占位行显示送达未知。

验收时追踪一次无附件成功、附件扇出、静默、失败、取消及提问。每个业务事件仅调用一次登记入口，逐目标断言持久记录与实际发送次数。注入登记失败验证恢复依据和告警，核对没有第二条发送路径。对照创建重放、终态竞争和跨租户错键，确认原目标、事件归属与授权检查。删除旧调用点及仅为其服务的代码和测试替身，避免以同参数透传函数替代。

#### 即时对话产物（FEAT-01、FEAT-02，S-05、S-06、B-05、E-04）

统一产物引用、版本身份和权限规则，按目标能力选择交付完成条件。Runtime attachments/tools.py 的 deliver_registered 保持唯一选路点。is_local_stream_channel(channel, web_surface_channels_from_settings(...)) 识别内置 WebChat 和配置启用的 MSSWWEB 等网页入口；OUTBOUND_CHANNELS 当前为企微。其他通道显式拒绝。用户已绑定企微也不能改变当前网页会话的显式交付目的地。单独请求的后台 PUSH 按其冻结目标执行。

1. 显式交付复用 _publish_to_conversation → publish_artifact_to_conversation。校验租户、目标 Run 与会话、用户、Agent、源产物归属及可发布类型。按目标会话、Run、产物 ID 和 checksum 生成 source_event_id，复用唯一索引重试返回原 seq。目标会话事务写 ARTIFACT_CREATED，保存 WebchatAttachment 快照。提交成功即已发布，不代表已读或已下载。写失败如实返回，禁止降级发企微；提交后唤醒失败告警并靠持久流追尾恢复。
2. run_service._finalize_run 和 _finalize_failed 均调用 _run_output_attachments。保留这两条路径对当前 Run 可见 OUTPUT 的选择，失败结论照实显示。取消路径不另挂输出。每个 logical_file_id 先选最新版，再排除已经显式发布的同一版本，禁止回退挂载更早版本。现有排除集合只看 artifact_id，改为按 (artifact_id, checksum) 比对。已发布旧版和后续新版分别可取。旧发布记录缺校验和时保留原 ID 抑制并记录异常，禁止据此猜测版本或授予跨会话读取权。
3. API-04 网页共用 Gateway 的 api/webchat.py、webchat_streams.py 与 webchat_artifacts.py。按当前 surface 挂载 /api/v1/webchat 或配置启用的 /api/v1/msswweb。实时流使用 artifact.created 和既有助手消息附件投影，历史用同一持久来源。GET /artifacts/{artifact_id}/content 携 conversation_id 和 checksum。按当前入口认证，Runtime 核验所属主体、会话和版本，Gateway 复核 Agent 当前授权再读存储。允许同租户同平台用户同一已授权 Agent 跨入口读取可见会话，不凭来源通道放行或拒绝。撤权、错版本或无权会话不返回文件。
4. 即时网页交付不写 task.message_outbox、task_delivery、runtime.message_delivery 或后台未读，不调用 /internal/deliveries 和 Connector。发布事务不复制文件、不重新算哈希、不发网络请求。按两个入口分别比较首卡可见、断线补读、历史加载、下载首字节和完整下载耗时，记录 SQL 与 HTTP 次数。关闭 Connector 时两端仍须全部通过。

#### API-04 实时与历史如何收敛

Gateway webchat_streams.py 从发布快照生成 artifact.created。普通终态附件随助手消息落库，当前 message.completed 分支只填正文，客户端须在终态读回历史。webchat_history._message_items 当前对同页每条同 Run 助手消息都用发布列表替换 attachments，会覆盖普通输出，也可能把同一文件挂到提问和最终答复两处。按以下规则修正。

| 输入 | 用户看到的结果 |
|---|---|
| 同页有提问、显式发布 A、最终答复自带 B | 只在同 Run 最后一条位于发布之后的助手答复合并，按发布序排列 A，再保留原序 B。按产物与校验和去重，提问保留原附件 |
| 发布后取消、没有后续答复或答复在另一页 | 沿用 _publication_message，以发布自己的序号显示仅含文件的助手条目。禁止跨页补查或向更早的答复挂载 |
| 同一产物先后发布两个版本 | 各取自己的文件名、长度和校验和。相同版本重放只出现一次，其他 Run 独立展示 |

保留 list_messages 的 through_seq、总数与分页谓词，按页批读产物。发布卡片复用冻结的 WebchatAttachment，普通终态附件从保存的引用提取公开字段。public_events 的投影不得用当前行替换历史版本。复用 webchat_artifacts._reference_at 的当前版本与版本历史匹配规则，缺失版本或已删除时卡片标为不可用，内部留档禁止投影。下载时重新核验，跨会话还须存在目标会话该版本的发布事实及相同源主体。channel_retention 清理流重放时保留发布行，历史可见期内同步保留引用版本。

回归在同一组持久数据上对照实时、终态重读、固定水位翻页和下载字节。将 A 与答复放在同页和相邻页分别验证，覆盖中途提问、失败结论、取消、旧版失效和跨会话未发布版本。检查每页查询数随附件数保持稳定。

### 3.3 数据与身份

- muad_message_delivery.identity 生成消息键，contracts/delivery.py 统一目标键和请求校验。保留 execution:{id}:final、human:{id}、run:{id}:{artifact_id} 及现有 Run 消息键。普通重试保持原键，独立用户重发使用独立消息身份。交付唯一性为租户、消息键、目标键。键与 owner、目标或冻结内容冲突显式拒绝，不覆盖历史。重放比较不可变业务字段，排除重渲染文案、临时链接和租约。
- task.message_outbox 记录准备和交接。复用现有唯一约束、到期索引、租约与 attempts。PENDING 待交接，APPLIED 已受理，FAILED 确定拒绝。交接无回执先用原键重放受理，耗尽后标 UNKNOWN 并修改 CHECK，避免把受理成功但 ACK 丢失记为渠道失败。关闭的提问记 CANCELLED，取消不得覆盖实际送达。按目标保存原始消息类型和受信引用，不复制文件字节。
- runtime.message_delivery 与 attempt 是外发事实。复用 0055 的唯一键、到期和租约索引。明确区分发送中与最终回执。利用 attempt.result_json保存分项状态和脱敏原因，禁止写外部凭据、签名 URL 到日志或展示摘要。主行已有回执与尝试行在同一确认事务中更新，查询不得逐条加载尝试历史。
- 站内 task_delivery 继续持有网页后台任务入箱尝试、原 DELIVERY 事件身份和历史记录。取消所有新外发写入。历史已结算外发和站内记录沿用原物理行。统一查询将旧表作为历史和站内事实来源，任何新外发不得写入该表。保留事件归属和 schedule_retention.py 清理顺序。

```mermaid
erDiagram
  TASK_EXECUTION ||--o{ MESSAGE_OUTBOX : "按消息和目标"
  TASK_EXECUTION ||--o{ TASK_HUMAN_INTERACTION : "提问"
  TASK_EXECUTION ||--o{ TASK_DELIVERY : "站内"
  MESSAGE_OUTBOX o|..o| MESSAGE_DELIVERY : "租户及双键逻辑关联"
  MESSAGE_DELIVERY ||--o{ MESSAGE_DELIVERY_ATTEMPT : "租约代次"
```

### 3.4 接口和事务

**API-01 Worker → Runtime**。在现有 POST /internal/message-deliveries 原位切换到有界同租户批次。Worker 是该内部接口的调用方，发布时停旧消费者。contracts 中唯一批请求包含 tenant_id 和 items，每项包含 owner_id、kind、message_key、target_key、route、payload。沿用服务身份校验与租户一致性，限定总字节和条数。结果按消息键和目标键关联，每项给出受理或重放的 delivery_id、状态，或明确拒绝原因。缺项、错键、重复项和事务未确认都不能标 APPLIED。批次格式错误整体拒绝，合法批次逐项判定，坏项不得拖累其他项。只在提交后返回已受理。

- Worker 复用现有租户公平游标，同批有界领取并跳过锁定行，提交后联网。Worker 同租户每批取一次有效设置，设置失败不消耗发送预算。按租约所有者、原截止和尝试号条件批量结算。单条到达立即交接，不等凑批，提交后唤醒，轮询仅补漏。跨租户慢请求受既有连接池和并发预算约束。
- Runtime 在 message_delivery_registration.py 批读租户内任务、修订、授权路由、交互与产物。TASK_RESULT 按实际终态决定允许的载荷，失败和取消只接受受限正文。成功 OUTPUT 复核当前尝试、版本、归属、类型和校验和，包含直接子任务。单结果文件核对 task.result_artifact_id。仅由可信行重建产物引用。已受理的同身份重放不产生第二次唤醒或改写。批量插入冲突后查回原行，按项比对。
- HUMAN_QUESTION 必须绑定同租户、同 execution、owner_user_id、agent_id、有效 PUSH 路由和 OPEN 且未超期的交互。实际发送前按 owner_type 复核。RUN 保留 _human_question_open 的等待中断检查，TASK 查询交互及执行等待、取消、截止状态。message_delivery_pump.py 发送 TASK 时从 intent.owner_id 取 task_id，删除靠 _task_id_of 从 execution 前缀反推身份的做法。不得把 Task 问题绑定到 Run 的旧回复流。

**API-02 Runtime → Gateway**。复用 POST /internal/deliveries 和 DeliveryRequest。Runtime 唯一客户端负责 HTTP，muad_message_delivery.receipts 严格校验封套。Gateway 发送前继续复核授权，保留原消息身份与流关闭语义。显式拒绝须区分永久拒绝与确定未发的暂时故障。成功必须为 HTTP 200、code 为字符串 0、accepted 和 delivered 严格为真、结局自洽。文本允许省略 outcome。只有实际替代交付才认 DEGRADED，显式工具需要可用的取件链接。file_only 禁止替代取件，确认无法直传时在发送前失败并保留文件，矛盾的降级回执记 UNKNOWN。矛盾、占位、未知代理错误、发送后超时和坏响应统一 UNKNOWN。连接未建立且可恢复才回 NOT_SENT；确定永久错误 FAILED。稳定键冲突禁止自动重发。

### 3.5 发送、回执与恢复

**租约与恢复。** message_delivery_due_statement 只取 PENDING。test_epoch_fencing_and_crash_takeover 直接调用 reserve，不能覆盖真实泵重启。保留正常扫描，在现有维护节拍按 ix_message_delivery_lease 限量锁定已过期 DELIVERING（跳过锁行、数据库时钟、核对 tenant、attempt、epoch）。把过期裁决与直接 reserve 的接管入口统一，禁止绕过。复用 MessageDeliveryAttempt.result_json，不新增第二套尝试表。

| 证据 | 唯一允许的处理 |
|---|---|
| PENDING 尚未授租 | 正常领取，租约事务提交后才允许发请求 |
| 已授租后明确未发送且可恢复 | 同事务写尝试回执、清租约、设置下次时间。耗尽转 FAILED |
| 送达或已降级 | 同事务关闭尝试和主行，回放只读首次有效结论，不因 epoch 增大重新发送 |
| 进程退出、租约到期且没有可信结论 | 当前尝试和主行一并落 UNKNOWN，禁止自动接管发送。授租提交到真正发送之间崩溃也可能漏发，接受待核实并告警，避免为每次正常发送再加一次写入 |
| 迟到确认 | 普通 ACK 必须持有效租约。仅可信同目标、同尝试、同代且无更新尝试的确定送达证据可通过条件更新核实 UNKNOWN，拒绝冲突和倒退。没有证据保持未知，禁止调用发送接口探测 |

维护扫描与续租、确认竞争均以同一行锁和条件更新裁决。保留当前租约续期，失租立即停止后续动作。只改变 message_delivery 的过期决策，不改变共享 delivery_lease.py 其他消费者的接管协议。没有回执查询能力时不假设能自动找回结果。

**防止下游再发。** Gateway api/delivery.py 的 reserve 失败当前允许继续派发；持久外发请求在确认尚未派发时返回可恢复未发，已入流但执行未知只返回未知。核对部署租户、目标和请求指纹。Connector outbound.py 的 _execute 目前对较高 epoch 可能越过旧成功回执，消费循环还会重试 FAILED。复用 reply_store 的逻辑键，将“读后发送”改成发送前原子占位：同一身份已有成功、降级或未知时直接返回，进行中不二次发送。只有能证明无副作用时才能释放。同键不同不可变内容拒绝。持久命令重放时若存储丢失、过期或所有者不明，不能仅靠缺键放行，需校验命令是否首次消费；无法证明则 UNKNOWN。保留原流 handoff 的期限、bot 租约和进度语义。仅对有持久交付键的命令收紧，排队失权且明确未执行时可交给有效持有者。

**多件消息。** Connector._message 当前附件循环只显式处理 FAILED 和 DEGRADED，外层对 FAILED 可能重试整条。与 Gateway._deliver_with_attachments 共用 muad_message_delivery.receipts 中的分项判定。按冻结顺序执行正文和各 artifact_id，记录已确认项、当前项和未尝试项。仅全部明确完成才报成功，有真实替代则降级。任一不确定立即停止；已有成功后禁止整条重发。后续单项仅在可证明未发且仍持有发送资格时原位重试。已知部分失败返回分项明细与整体失败，部分未知返回未知。将有界分项结果从 CommandResult 经 DeliveryResponse 传至 attempt.result_json，键仅使用正文位置或受权产物引用。进程崩溃丢失的分项证据保持未知。无独立分项证据不得把整条成功复制给失败附件。显式工具重放须保留实际可用的授权取件凭据或按权限重新签发，不能凭空承诺链接。

**观测与性能。** 复用现有指标记录受理、发送、恢复、拒绝和耗尽，分开统计队列等待与渠道耗时。记录最老待发年龄、未知和部分交付数，标签禁止用户标识、正文和凭据。新增占位成本以替换原 Redis 查询为目标。Runtime 的 TenantMessageDelivery 当前逐操作取设置，单独计量实际远端请求，复用同次投递的有效策略快照，权限仍逐次复核。批量交接的设置获取和 Runtime 请求次数按同租户批次数增长；单条路径的额外交接、显式工具的持久化和唤醒耗时均单列。

1. 冻结可复现基线，记录 HEAD、工作区补丁和未跟踪源码的摘要、依赖锁、迁移版本、设置、连接池、并发与数据种子。相同隔离环境交替运行基线和候选，预热后重复采样，保留原始样本、分位数和波动区间。禁止使用 dev 库。
2. 分开测空闲首条、突发、多租户持续负载、单慢目标拖累，分别覆盖正文、问题、显式文件、多附件、失败通知。输入相同到达序列，量业务提交到渠道确认及工具调用到返回。核对接收总数和每目标次数，漏发、超时单列，禁止只取成功样本。
3. 比较 P50/P95/P99、稳定吞吐、CPU、内存、连接池等待与每成功目标 SQL/HTTP/Redis 操作数。用执行计划检查到期、过期和分页查询。若任一场景有可重复退化，先查逐条设置、轮询等待、锁与批大小；无法消除或差异不确定则不切换。当前无实测值。

### 3.6 统一读模型（API-03）

复用 muad_common.task_delivery 的 FINAL_MESSAGES_SQL 与 muad_message_delivery.summary.delivery_summary。抽出同一参数化的每目标事实查询供概览复用，概览只取计数需要的列，不扫描产物。按 tenant、TASK owner、message_key、target_key 对齐。渠道事实优先于交接，PREPARING、PENDING 以及已受理且 Runtime 尚在排队或发送中的记录对外统一为 PENDING。仅有 APPLIED 且缺 Runtime 行、交接 UNKNOWN 或外发 UNKNOWN 均为 UNKNOWN，明确交接拒绝为 FAILED。取消未发显示 CANCELLED。无行时先识别 NONE。其余未终态任务尚无最终交付结论，delivery_summary 为空。终态再区分 no_change 静默和缺证据。相同消息多个目标结局不同为 MIXED，分项部分成功同样显示明细。DeliveryItem 增加 parts 数组，元素含 kind（TEXT 或 ATTACHMENT）、ordinal（正文 0，文件从 1 起）和 TargetStatus，缺分项证据返回空数组。单目标有未知则标 UNKNOWN，全部有结论且有失败则 FAILED，否则按真实降级或成功展示。已终止且明确未尝试的部分为 CANCELLED。按内部目标键稳定排序，不暴露键。历史、详情、导出只计 final，问题单独按交互键追踪。站内结果保留入箱依据。

overview_sql.py 当前仅统计 task_delivery 失败。保留按时间窗内创建的根任务选集和按失败投递计数的语义，含提问、站内及外发，按目标去重，不计重试次数、UNKNOWN 或静默。Console 与导出只读共享投影，同一页一次批查；少权限用户不得据明细反推其他接收人。

## 4. 部署与运维

1. 在隔离副本按租户、目标、类型、租约和尝试状态盘点。迁移 immediate_route_id，优先取创建时的原 PUSH 记录，包括附件接手后作废的原记录，歧义不得任选。历史未使用 target_key 的旧请求按原路由核账，禁止将新哈希视为重发许可。
2. 暂停接收新写入及新领取，排空有效租约、在途命令与旧消费者。核对 Worker → Runtime 已受理但未回写的行。已存在 Runtime 事实优先，排除 outbox 接手时作废的占位。旧外发终态原位只读，保留原尝试和事件归属。迁走的旧待发项同事务标为已移交，更新所有状态约束和清理谓词，查询排除已移交及被发件箱接手的作废占位。历史缺内容不伪造可发送载荷。无发送尝试且仍有效的项按原键冻结；曾发送且无确证、旧超时或部分成功转待核实。站内行留在原路径。
3. 按租户对账数量、附件版本、键冲突、历史导出、未读和待发清单。一次部署切换所有调用方，禁用旧外发领取。删除 Worker HttpDeliveryClient、_send_and_interpret、_interpret_result、旧问题扫描和独立外发写入。保留 HttpWebchatInboxClient、事件及清理依赖。架构测试禁止 Worker 再直调 /internal/deliveries。
4. 开放发送前可回滚隔离迁移并还原旧版本。开放后先停发、保全新增回执与在途记录并逐项对账，前向修复；不得直接恢复旧快照重放。禁止双写和双消费者竞争。

## 5. 风险、规则与验证

IM RULE-015 优先于 worker/harness-worker 中“解析失败即重试”的旧约定。通过 Spec Delta 改正投递事实归属、过期租约核实、Gateway 去重故障降级和 Connector 重放要求。保留站内幂等恢复。跨服务验证仍由所有者执行。schedule_retention._pending_message_outbox 同时保护准备中、待交接及 Runtime 仍在处理的任务，未知记录在审计保留期内可查，清理不得清掉未决产物。旧版渠道能力不支持逐项确认时，不能发明成功事实。

独立包回归放在 `tests/message_delivery/`。用冻结样本验证所有键与旧数据一致，表驱动覆盖矛盾封套、部分成功、未知和混合目标。用可计数端口验证失租停止、迟到确认、超时及明确未发的重试预算。相同意图分别经显式工具和后台泵竞争，只允许一次实际发送。用同组事实对照 Worker 与 Console 输出。补充 tests/architecture/test_import_direction.py，检查新包依赖、contracts 反向引用和应用绕过统一入口的调用。各消费应用独立安装后执行导入与启动检查，确保根工作区依赖不会掩盖漏声明。

建议在隔离环境执行下列回归，另补真实泵重启、Connector 命令重复消费、部分发送、切换对账与架构边界测试。现有 test_delivery_timeout_is_a_retryable_failure 应替换为请求未建立与读取超时两种不同断言。不可只用直接 reserve 的单测。

```sh
uv run python -m pytest -q tests/agent_runtime/test_capacity_webchat_history_queries.py tests/agent_runtime/test_capacity_webchat_public_projection.py tests/agent_runtime/test_capacity_webchat_artifact_resolve.py tests/agent_runtime/test_msswweb_cross_entry_conversation.py tests/gateway/test_msswweb_surface.py tests/gateway/test_msswweb_chat_auth.py tests/gateway/test_capacity_webchat_artifact_download.py tests/gateway/test_capacity_webchat_gateway_sse.py
uv run python -m pytest -q tests/agent_worker/test_delivery.py tests/agent_worker/test_task_message_outbox.py tests/agent_runtime/test_message_delivery.py tests/agent_runtime/test_gateway_delivery_client.py tests/agent_runtime/test_attachment_tools.py tests/gateway/test_delivery_api.py tests/im_connector/test_outbound_frame_pacing.py tests/architecture/test_import_direction.py
```

## 6. 需求追溯与 Spec Compliance Matrix

| 用户与需求 | 规则 | 设计与验证 |
|---|---|---|
| US-01 FEAT-01、FEAT-02 | im/harness-im RULE-im-005、RULE-im-006、RULE-014、RULE-019 | §3.2 API-04，S-05、S-06、B-05、E-04 |
| US-01 FEAT-01 | im/harness-im RULE-016、RULE-021、RULE-023 | §3.2、3.5，S-01、S-02、S-03 |
| US-01 FEAT-02 | worker/harness-worker RULE-003、artifact/harness-skill RULE-018、secret/harness-secret RULE-001 | §3.2–3.4，B-01、B-02、B-03 |
| US-01 FEAT-03 | im/harness-im RULE-015 | §3.4–3.5，E-01、E-02、E-03 |
| US-02 FEAT-04 | persistence/harness-data RULE-data-001 | §3.6、4，S-04、B-04 |
| US-03 NFR-ARCH-01 | arch/harness-arch RULE-001、persistence/harness-data RULE-001 | §3.1–3.4、§5，独立包单测、依赖检查、调用方扫描与安装验证 |
| NFR-PERF-01、NFR-REL-01 | test/harness-test RULE-test-001 | §3.5、4，隔离压测及故障注入，E-01 至 E-03 |
