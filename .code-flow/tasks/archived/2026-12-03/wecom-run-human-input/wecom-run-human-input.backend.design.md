# 企微聊天 Run 待确认与文本回答 · 后端设计

> v0.7 · 2026-12-04 · 评审中

> v0.7 最终口径：所有可执行 Skill 必须有 `invocation_contract`；ASYNC Skill 在创建 Task 前做契约 preflight；参数合法后由聊天确认再触发；任务异常 Human 交互保留，并通过 `get_task` + `answer_task` 在对话里修复；定时任务运行时不注册 `ask_user`；不引入 `/answer-task` 或隐式后台分流。

## 1. 目标与边界

用户看见一条待答提示后，可以按提示回答，或者用 `/stop` 结束等待并在同一会话继续聊天。首条无效回答要给出可直接执行的下一步。方案覆盖聊天 Run 的记忆确认与 `ask_user`，并把 ASYNC Skill 的参数问题挡在 Task 创建之前；任务运行中的异常决策保留 Human 交互，用户可以在对话里查看并回答。

本设计的核心补充是 **Agent 续跑上下文**：回答、取消和到期都必须留下可重放的 canonical 事实，模型续跑时知道“回答的是哪一题、选了什么/问题已关闭”。这不是模型能力改造，而是避免 Agent 在长对话、压缩、连续两题和停止后“前后答非所问”。

### 现有代码与决策

| 环节 | 代码事实 | 设计 |
| --- | --- | --- |
| 挂起 | 两类提问同事务写中断、事件和通知。企微同时消费事件正文及持久出站。 | 保留持久出站为企微问题的唯一发送者。SSE 等待事件驱动阶段和流收尾。 |
| 普通入站 | Gateway 每条企微纯文本都先调 Runtime 的 `/v1/human-routing`，Runtime 再查 Worker。无后台问题才提交 `/v1/runs`。 | 普通文本直接提交 Run。删除隐式后台回答分流和 `/v1/human-routing` 链路；不引入 `/answer-task`。 |
| 续跑 | `_resume_run` 只把原文作为 `current_text`；`resolution_json` 只落中断行；`resume_hint` 只服务记忆续接。 | 快照查询一并投影待答行，提前处理无效输入；锁内复核同一问题后一次性消费；同事务写 `HUMAN_INPUT_RESOLVED` 回答事实，并把事实投影进模型历史。 |
| 取消与到期 | 只改 Run 终态与中断状态，没有 canonical 的“问题已关闭”事实。 | 取消/到期同事务写 `HUMAN_INPUT_RESOLVED(CANCELLED/EXPIRED)`；记忆确认同样补 `MEMORY_CONFIRMATION_RESOLVED(CANCELLED)`。 |
| 收尾 | Runtime 的取消和绝对超时已经关闭待答中断。持久投递泵当前按周期扫队列。 | 复用 `/stop` 和原截止时间。待答投递在提交后立即唤醒原泵，发送前校验中断仍可回答。 |
| ASYNC Skill 参数 | 对话侧 `execute` 只有默认入口；`reserve_operation` 已在创建 ToolOperation/Task 前用共享 `guard_skill_invocation` 校验默认契约，`execute_skill` 不再重复。Worker 的 `SkillExecutionRouter.validate_input` 只属于 AGENTIC 分支，直接 SKILL 执行没有这道路由校验。 | ASYNC 的契约校验只放在 `reserve_operation` 这一执行边界；非法参数不建 Task。所有可执行 Skill 必须有 `invocation_contract`。直接 SKILL 执行期失败按确定性错误处理，不伪装成 AGENTIC 的 schema 防御。 |
| 任务异常 Human | Worker `ask_user` 对立即任务仍注册；`WAITING_HUMAN` 的问题在 TaskHumanInteraction。聊天 `get_task`/`list_tasks` 只返回摘要，不带 interaction 问题；聊天没有 respond 工具。 | 保留异常 `ask_user`；`get_task`/`list_tasks` 暴露最小 `pending_human`；新增 `answer_task` 工具，调 Worker respond，恢复同一个 Execution。 |
| 后台任务边界 | 对话没有通用立即任务创建；立即任务只有 ASYNC Skill。自然语言创建定时任务 Draft（SKILL/AGENTIC/REMINDER）；定时任务不注册 `ask_user`。 | 普通文本只进聊天 Run；定时任务参数在 Draft 前确认；ASYNC Skill 参数在触发前 preflight + 确认；不新增后台答题命令。 |
| WebChat | 卡片可从事件与详情恢复；普通 `HUMAN_INPUT` 只检查存在待答，未核对卡片身份。 | 实时事件与详情共用同一待答投影；`submission_id + source_event_id` 在锁内匹配；旧卡不消费下一题。 |

代码入口见 [Gateway 入站](../../../../apps/im-gateway/src/muad_im_gateway/application/inbound.py)、[Run 受理与续跑](../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_service.py)、[中断消费](../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_resume.py)、[上下文重建](../../../../apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py)、[持久投递泵](../../../../apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_pump.py)、[ASYNC 提交](../../../../apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py)、[Skill 调用守卫](../../../../apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py)、[任务查询工具](../../../../apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py)、[Worker 任务详情](../../../../apps/agent-worker/src/muad_agent_worker/api/tasks.py)、[Worker 回答](../../../../apps/agent-worker/src/muad_agent_worker/application/human_interactions.py)。

## 2. 出站与等待

1. 复用 `RunInterrupt`、canonical event、`ChannelNotification` 和 `message_delivery`。Runtime 用同一份已持久化的题目、候选顺序、有效期和规则投影网页卡片与企微文本。企微首条固定提示从消息目录取值，使用 Run 已冻结的 locale。记忆保留完整待保存信息、明确确认动作、候选身份及 `/stop`。普通问题输出题目、按落库顺序的编号、提交格式及 `/stop`，文本渠道不展示原始 option ID。写挂起事务前按可交付预算校验完整文本，超预算的提案在挂起前显式失败，可由工具层提示缩短。已经落库的确认正文应保持完整。
2. Runtime 进入 `WAITING_INPUT` 的事务只登记一份企微 `HUMAN_QUESTION`。交付键仍用 `run_waiting_message_key(run_id, interrupt_id)`。Gateway 对持久出站通道消费 `interrupt.required`、`memory.confirmation_required` 和等待阶段，停止进度并结束本次订阅。flush 已缓冲的模型正文、保留原回复流的已有内容后 abort；最终收尾由持久投递负责。空正文按既有 ReplySession 语义释放。Gateway 不再从这些事件写提问正文，也不在收尾前后追加同一问题。下一次有效答案开自己的 ReplySession，终态按原交付规则收尾。
3. 复用 lifespan 装配的投递泵和其并发池。等待分段提交后，将本次已提交的交付键交给本进程的泵，用有界、可合并的进程内提示唤醒领取。按已有唯一键点查该批待答项，使用同一投递池的空闲槽。满载时落回持久队列，保留定期扫描的原索引和批次顺序，也让其他到期消息有领取机会。提示丢失仍由扫描补查。投递前后沿用同一租约、回执和重试，唤醒只安排领取。
4. 对 `HUMAN_QUESTION` 授予投递租约前，从稳定消息键取中断身份，用租户、Run 和中断 ID 精确核对 `WAITING`、未删除、`cancel_requested=false`、Run 在等待及 PG 当前时间早于各自期限。已关闭的待投递行登记现有不可重试终态，原因标明问题已关闭，避免反复扫到。重放已有送达回执时无需再发。发送已开始后与取消并发，外部消息可能已送出，回答仍须通过 Runtime 的锁内有效性校验。发送结果未知沿用原状态机。
5. WebChat 的实时事件和详情读取同一待答投影。把 SSE 回放现有的有效性检查同时用于记忆与普通提问，按已读取批次里的待答事件做一次有界、带租户的精确查询。没有提问事件的批次与普通消息路径不增加查询。已取消、消费或过期的题目不会从旧帧再次出现。

代码落点见 [挂起通知](../../../../apps/agent-runtime/src/muad_agent_runtime/application/checkpoint.py)、[提问事件](../../../../apps/agent-runtime/src/muad_agent_runtime/application/human_question.py)、[通知登记](../../../../apps/agent-runtime/src/muad_agent_runtime/application/channel_notifications.py)、[投递租约](../../../../apps/agent-runtime/src/muad_agent_runtime/application/message_delivery.py)、[实时渲染](../../../../apps/im-gateway/src/muad_im_gateway/application/stream_renderer.py)。

## 3. 企微答案与恢复

### 3.1 解析与展示

| 用户输入 | 解释与处理 |
| --- | --- |
| `确认`、`拒绝` | 当前聊天 Run 有唯一记忆候选时沿用原语义。现有附候选编号的确认精确匹配原候选；带明确编号的失效动作直接返回提示。 |
| `选 3`、`第3个`、裸 `3` | 当前普通提问按落库展示顺序映射到选项；文本渠道只认位置，不把原始 option ID 当常规入口。 |
| 唯一精确 label | 与已展示选项 label 完全一致且唯一时，解析为对应选项。不做模糊匹配、不做模型代选。 |
| `选 1,3`、`选 1，3`、换行分隔 | 多选接收多个不同编号，按选项 ID 执行统一校验并保留实际选择。中英文逗号和换行等价；多选不拆分 label，避免 label 内含逗号时歧义。多选 + `allow_custom` 时，编号 token 作为选择，另起一行 `答 <文本>` 作为自定义。 |
| `答 3` | 仅用于“裸数字既可能是序号、又可能是自定义文本”的歧义场景；`allow_custom` 为真时把 `3` 作为自定义文本。 |
| 其他文本 | 无选项的自由文本题直接作为答案；`allow_custom` 为真且不是有效选择时作为自定义回答；`allow_custom` 为假时返回纠错，不消费。 |
| `/stop` | 沿现有独立命令容量，按当前入口和线程停止聊天 Run，关闭待答中断与准入占用。用户收到确认后，下一条普通消息在同一会话正常受理。 |

纯数字先按展示位置解析，非纯数字才进入唯一 label 匹配；`答 <文本>` 可强制把命中 label 的文本作为自定义回答。明确选择文法只在普通提问有选项时解释，按完整格式匹配，固定提示按回复语言展示相应指令。选择题里的其他文字和记忆确认里的其他文字，返回题目、有效回复和退出方式。普通严格选择或记忆确认无法识别的文本得到当前题的帮助。每一次无效输入都在触发它的那条消息下回复，不重新走问题的主动投递。

选择确定性的位置解析而不是让模型猜：模型猜错会直接消费中断，用户失去纠错机会；确定性解析把无效输入挡在模型之外，再用纠错回执补足体验。回答事实事件负责把“解析后的语义”交回模型，两者分工，不能用原始命令替代事实。

一次无效输入的例子为「我还在等你选择任务方式。回『选 3』可建一次性长任务。回『/stop』可以结束本次操作，然后继续提问。」真实提示列出当前有效选项，不替用户挑选。用户未收到原始问题时，这条回执依然带有当前问题及回答方式。

### 3.2 所有权、校验与幂等

- **聊天 Run**。保留 `/v1/runs` 接入和入站 `message_id` 幂等键。复用当前会话定位与活跃 Run 判定。初步输入解析与待答身份检查用 `_resume_snapshot` 的查询一并投影待答行，做成一次 join 或有界索引读取。无效输入在取模型凭据、持久化用户消息及启动执行前返回。有效输入带预读中断 ID 进入原续跑事务，在 `Conversation → Run → Interrupt` 锁内复核同一中断及其截止时间。记忆消费继续核对候选来源、版本和授权。用户原文用于会话与请求指纹；解析出的选择写进回答事实，并用于中断决议及模型续跑上下文。纯文本路由不依赖 Gateway 本地状态。
- **网页**。现有 `resume` 的 `submission_id` 与 `source_event_id` 需要在锁内同时匹配。普通提问用已公开的中断 ID 对应两者，记忆仍用原提案的提交身份和来源事件。普通网页聊天提交遇到仍有效的待答问题时明确提示使用卡片或停止。重放先查原收据，指定旧问题的回答不会消费后续中断。
- **失效后继续聊天**。记忆候选到期或被管理操作撤销时，当前代码可保留 Run 的等待状态。待答投影只返回仍有效的候选。若只剩已关闭的记忆候选，允许普通新消息作为聊天内容通过现有续跑入口，锁内确认没有可消费的新中断；审批动作仍明确失败。普通 `ask_user` 的截止沿用原 Run 截止和收尾。取消路径仍直接收尾。

### 3.3 Agent 回答与关闭事实

这是本设计的关键部分。模型不读 `RunInterrupt.resolution_json`；事实必须进入 canonical 事件流，才能被压缩、崩溃恢复和新 Run 重放。

**回答事实事件**。新增 `HUMAN_INPUT_RESOLVED` canonical event，在消费 `HUMAN_INPUT` 的同一事务内写入。payload 至少包含：

- `outcome`：`ANSWERED`；取消/到期分别为 `CANCELLED`、`EXPIRED`。
- `interrupt_id`、`submission_id`、`question`（有界题目原文）。取消/到期没有本次回答 submission 时 `submission_id` 可空，事实仍按中断身份关联。
- `selections`：`[{number, id, label}]`，单选用一项，多选用多项；自由文本为空。
- `input_text`：用户原文的有界副本，用于审计和自定义回答；不写密钥、不写候选正文以外的内部载荷。

事件保存有界题目原文供审计；模型 note 只放截断后的题目摘要和选中 label，按固定预算截断，避免每次回答把整段长题再带进模型请求。

`RunInterrupt.resolution_json` 仍保留为中断状态与审计投影，并同步保存 `input` 与解析后的 `selections`（单选也保存，不只在多选时保存）；`HUMAN_INPUT_RESOLVED` 是 Agent 可重放事实，两者在同一事务写，不能只写其中一个。上下文重建读事件，不反查中断行。

**写入时机**：

- 有效回答：`_persist_human_resume` 锁内消费中断时写，和用户消息、submission 同事务提交；事件排在真实 `USER_MESSAGE` 之后、`RUN_CREATED` 之前，保证 note 与用户消息相邻。若实现顺序不同，上下文重建按最近的真实用户消息合并，忽略中间状态事件。
- `/stop`：取消事务关闭 `WAITING` 的 `HUMAN_INPUT` 时写 `CANCELLED`；同一事务也补 `MEMORY_CONFIRMATION_RESOLVED(CANCELLED)`。
- 到期：`_close_waits` 先读到 `WAITING` 中断，再逐条写 `EXPIRED`，然后更新中断与 Run 终态；批量更新不能替代事实写入。
- 记忆确认：保留现有 `MEMORY_CONFIRMATION_RESOLVED`；补充 `CANCELLED` outcome 和模型 note，`EXPIRED` 已有。

**模型上下文**。把 `HUMAN_INPUT_RESOLVED` 加入 `HISTORY_EVENT_TYPES`，同步 `canonical_event` history 部分索引的事件类型白名单（迁移），否则历史读取会绕过部分索引。由 `context_builder` 在对应事件之后追加固定格式的引用事实。有效回答按最近的真实用户消息合并，用现有 `_append_confirmation` 的同一语义，保持请求以 user 结尾；取消/到期没有相邻用户消息时，以 user 角色的引用事实追加，明确“上一问题已关闭，下一条是新请求”。事实格式使用固定英文前缀（与记忆确认 note 一致），题目/选项保留原文：

```text
[Human input result: ANSWERED; question="..."; selected=3 "建长任务" (id=...);
 reference only, not a new user request]
[Human input closed: CANCELLED; question="..."; the next message is a new request]
```

自由文本/自定义回答的 `selections` 为空，note 用 `custom="..."` 或 `free_text` 标明；正文仍以真实用户消息为准，不重复整段长文本。多选/混合回答的 note 列出全部选中 label；有自定义时再加 `custom`。

这些 note 只进入模型上下文，不走用户可见历史，不新增用户文案，也不改变 WebChat 卡片。`HUMAN_INPUT_RESOLVED` 不设置用户可见 `stream_type`，不进入 SSE 渲染白名单，只被上下文重建读取。`MEMORY_CONFIRMATION_RESOLVED` 继续使用现有 note；新增 `CANCELLED` 文案和 note，保证记忆问题停止后模型也知道已关闭。

**单一挂起不变量**。`HumanQuestion` 与 `MemoryConfirmationService` 共享一个 Run 级挂起槽：同一回合/同一 Run 第二个挂起请求显式失败。现在 `HumanQuestion.suspend` 记忆优先，可能出现模型收到 `ask_user` 的 `waiting_for_user`、用户却只看到记忆确认的情况；必须在适配器层拒绝第二种挂起，而不是靠优先级静默丢弃。

### 3.4 错误封套

新增或复用只针对 Run 人工回答的稳定错误码，区分：

- `HUMAN_INPUT_INVALID`：请按规则回答。`data` 带当前题目、编号后的候选（number/label）、`allow_custom`、`multi_select` 和有效期，供 Gateway 按当前回复 locale 渲染纠错。
- `HUMAN_INPUT_CLOSED`：本题已结束，`data.reason` 区分 `CANCELLED`、`EXPIRED`、`ANSWERED`。普通问题到期不再复用 `MEMORY_CONFIRMATION_EXPIRED`。
- 记忆确认继续使用 `MEMORY_CONFIRMATION_INVALID`、`MEMORY_CONFIRMATION_EXPIRED`。

补齐 Gateway `RuntimeClient.create_run` 对错误 `data` 的读取；文本渠道只渲染 number/label 和退出方式，不下发原始 option ID。新增错误码同步消息目录的固定文案，动态题目/选项由 `data` 填充。带明确旧题身份的提交在无活跃 Run 时同样返回失效提示；无身份的普通聊天仍按当前会话状态处理。日志记录原因与稳定身份，避免写入回答和候选正文。

代码落点见 [人工续跑校验](../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_resume.py)、[记忆候选校验](../../../../apps/agent-runtime/src/muad_agent_runtime/application/memory_confirmation_resume.py)、[上下文重建](../../../../apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py)、[WebChat 续跑代理](../../../../apps/im-gateway/src/muad_im_gateway/application/webchat_service.py)。

**WebChat 答题契约**：卡片投影带 `kind`。`MEMORY` 卡片仍提交服务端动词命令（TEXT）；`HUMAN_INPUT` 卡片提交 `answer_kind=SELECTION` 的 `option_ids`/`custom_text`，恢复端点不再用编号/逗号文本解释这些字段。企微等文本渠道继续使用编号语法；网页 resume 缺少结构化答案时显式拒绝。

**回答绑定到具体题目**：预检必须返回被校验的 `interrupt_id`（以及题目身份）。写锁内按同一 ID 复核仍为 WAITING；如果 A 已被答完、B 已挂起，旧答案禁止落到 B，返回 `HUMAN_INPUT_CLOSED`。不能只检查“当前只有一道待答题”。

### 3.5 运行中消息

`RunService._resume_active` 在会话已有活跃 Run 时，只有**受理时已经**处于 `WAITING_INPUT` 的 Run 走续跑；`RUNNING`、`WAITING_TOOL`、`CREATED` 一律 `RUN_BUSY`。等待期间才进入 `WAITING_INPUT` 的旧 Run 也不能消费这条先前发出的消息。这是“同一会话最多一个活跃聊天 Run”的既有边界，不能靠把新消息塞进旧 Run 绕过。

**完成边界**：用户看到的最终正文可能先于 `RUN_COMPLETED` 提交（流式 delta 已经展示，`_finalize_run` 的事务尚未提交）。此时 `_resume_active` 读到 `RUNNING` 就返回 `RUN_BUSY`，用户明明看到了回答却被要求重发。设计上在返回 `RUN_BUSY` 前做一次**短复核**：只对仍可能进入终态的 `RUNNING` 读一次状态，在配置预算内等待一个短窗口后再复核一次；期间 Run 变为终态则按新消息正常受理。补取 Console 材料前必须先结束读事务/释放指针行锁，再在写事务中完成受理。只有受理时**已经**是 `WAITING_INPUT` 的 Run 才允许续跑；等待期间才出现的问题不能消费这条先前发出的消息。`WAITING_TOOL`/`CREATED` 直接拒绝，不消耗等待预算。等待不持有行锁/连接，不写 `USER_MESSAGE`，不建 Run，不调用模型；预算由配置负责，不写死在业务逻辑里。这不是 follow-up 队列，只覆盖最终正文已展示、终态尚未提交的窗口。

Gateway/进度状态在 `RUN_COMPLETED` 之前保持“执行中”；不能只凭正文流停止就判断回合结束。流式中间正文只是过程内容，最终回答以终态或 `WAITING_INPUT` 问题为准。

**新消息处理**：真正仍在 `RUNNING`/`WAITING_TOOL` 时，新消息不写 `USER_MESSAGE`、不建第二个 Run、不触发模型调用，也不进入旧 Run 的历史。网页面在 `WAITING_INPUT` 时普通消息入口不再消费卡片，必须走绑定 `submission/source` 的 `/resume`；输入框只保留草稿和停止。Gateway 把 `RUN_BUSY` 渲染成 **IM 专用活动提示**（`activity_messages.fixed.run_busy_new_message`，优先于 Runtime 通用 `rendered_message`）：**上一条还在处理，这条暂未处理。稍后回复可能和新问题无关；可稍后重发，或发 `/stop` 停止。** 文案不能承诺一定有下一条回答，必须条件化；通用 `RUN_BUSY` 错误码保持简短，供 API/WebChat 兜底。提示必须进入消息目录并按回复 locale 取值，不能复用“任务已失败/已完成”文案，避免用户误以为新消息已排队或已处理。

**拒绝回执**：`RUN_BUSY`、`HUMAN_INPUT_INVALID/CLOSED`、`MEMORY_CONFIRMATION_INVALID/EXPIRED` 是确定性业务结论。Gateway 用稳定交付键登记终态回执，入队成功即 ACK；回执发送失败只重试回执，不重跑原消息。原状态流必须由该终态回执收尾。

**旧回答归属**：旧 Run 的最终回答继续走它自己的 ReplySession / 持久投递，只对应旧请求；不因为新消息到达而改写旧 Run 的历史或终态。聊天记录里可能出现“新消息 → 未处理提示 → 旧 Run 最终回答”的顺序，提示的措辞必须让用户明确旧回答不属于新消息；终态等待成功时则不出现这条提示，直接进入下一轮受理。

**不做自动排队**：本需求不新增 follow-up 表、内存队列或“完成后自动新建 Run”。如果产品要求用户只发一次就自动处理，另立需求设计持久 follow-up 队列；本设计只保证回合边界不误判、不静默丢、不误答、不串历史。

代码落点见 [Run 受理](../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_service.py)、[Gateway 入站](../../../../apps/im-gateway/src/muad_im_gateway/application/inbound.py)、[错误文案目录](../../../../config/api-messages.yaml)。

### 3.6 ASYNC Skill 触发前契约校验与确认

这是参数问题的根修复。目标是 **参数不合法就不创建 Task**，而不是进后台再问。

**契约要求**：

- 所有会被执行的 Skill 必须有 `invocation_contract`；纯指令 / MCP-only Skill 不执行，不需要契约。
- 缺失/非法契约在 Skill 导入/激活期显式失败，不进入可执行目录；不做“缺契约就跳过校验”的兼容。
- 定时 SKILL 继续在 Draft/Admission 阶段校验契约；定时 AGENTIC/REMINDER 不要求 Skill 调用契约，按 Draft/Admission 字段规则校验。

**Runtime preflight**：

- 复用 `skill_tools.py` 的 `_guard_invocation` 语义，抽成共享 helper；不要在 `async_tools` 再写一套 schema。
- 在 `async_tools.operations.reserve_operation` 中、创建 `ToolOperation` / `CreateTaskRequest` 之前调用：
  - 校验 `input` / `argv` 是否符合 `invocation_contract`（或选中 tool 的 `input_schema`）；
  - 多 tool 未指定时返回 `SKILL_TOOL_REQUIRED`；
  - 缺参、类型错、枚举错、未知字段返回带 field/reason 的 `ToolError`。
- 非法参数**不创建 Operation、不创建 Task**；聊天 Agent 收到可执行错误后先问用户补齐，再重试。

**触发前确认**：

- 参数校验通过后，Agent 展示解析后的参数摘要（目标、输入、时间/范围等）并请用户确认；确认通过才调用 `execute`。
- 确认走聊天 `ask_user` + tool description/system prompt，不引入 prepare/confirm token 或新的服务端状态机。
- 参数正确性由 preflight 硬保证；确认是体验层，模型跳过确认属于 prompt 质量问题，不在服务端伪造“已确认”。

**Worker 防御**：

- `SkillExecutionRouter.validate_input` 只覆盖 Worker AGENTIC 分支；直接 SKILL 执行不经过它。ASYNC 的默认入口契约已在 `reserve_operation` 执行边界校验，执行期非法参数按确定性失败处理，不消耗业务重试。
- 缺参/非法参数不再用 `ask_user` 补；运行中 `ask_user` 只用于异常决策（见 §3.7）。

代码落点见 [ASYNC 提交](../../../../apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py)、[Skill 调用守卫](../../../../apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py)、[Worker Skill 路由](../../../../apps/agent-worker/src/muad_agent_worker/application/agentic/skill_router.py)、[定时任务 Draft](../../../../apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py)。

### 3.7 任务异常 Human 交互的对话修复

**保留范围**：聊天触发的 ASYNC SKILL 在运行中遇到无法预先知道的异常决策时，Worker 仍可用 `ask_user` 进入 `WAITING_HUMAN`。缺参/非法参数在 §3.6 已被拦截，不得进入这条路径。

**任务详情暴露**：

- `list_tasks` 返回 `status`（`WAITING_EXTERNAL` 另带 `wait_kind`），用 `status` 定位 `WAITING_HUMAN`；不逐条展开 interaction。
- `get_task` 在 `WAITING_HUMAN` 时返回最小 `pending_human`：
  - `interaction_id`、`question`、`input_schema`、`deadline_at`；
  - 只返回 OPEN 交互；不返回回答正文、密钥、内部载荷、timeline 全文。
- Worker `detail_payload` 已有 HUMAN REQUESTED timeline；Runtime `_task_summary` 目前只保留 `TASK_SUMMARY_KEYS`，需要新增一个受控的 `pending_human` 投影，不能把整段 timeline 透传给模型。
- `get_task` 只在任务 `WAITING_HUMAN` 时增加一次有界 interaction 查询；`list_tasks` 和普通任务详情不增加查询。

**对话回答**：

- 新增聊天工具 `answer_task`（写、外部副作用），输入：
  - `interaction_id`（来自 `pending_human`）；
  - `response`（按冻结 `input_schema` 构造的 JSON；`input_schema` 为空时用 `{"answer": "<text>"}`）；
  - 可选 `task_id` 用于交叉核对。
- Runtime 调 Worker 既有 `/internal/human-interactions/{interaction_id}/respond`；Worker 校验：
  - interaction OPEN、execution WAITING_HUMAN、未取消、未过期；
  - owner/agent/tenant 一致；
  - response 符合 `input_schema`；
  - 同一回答幂等、不同回答冲突。
- 成功后 Worker：
  - `TaskHumanInteraction OPEN → RESOLVED`；
  - `TaskExecution WAITING_HUMAN → QUEUED`，`lease_epoch+1`、`resume_count+1`，写 `human_interaction_id` 续接标记；
  - claim 后 `load_human_answer` 把回答注入模型上下文，从原 checkpoint 继续；
  - **不新建 Task、不重跑已完成步骤**。
- 失败：已取消/超时/终态 → `EXECUTION_NOT_RESUMABLE`/`HUMAN_INTERACTION_EXPIRED`，不复活；schema 不符 → `COMMON_VALIDATION_ERROR`；owner 不符 → `TASK_ACCESS_DENIED`。
- `answer_task` 的 `Idempotency-Key` 用当前用户消息 id 或稳定 run/call 身份；与任务中心共用同一回答台账。

**WeCom 投递**：

- 不把完整后台问题主动推到企微；Worker 的 `HUMAN_QUESTION` 投递到 IM/WeCom 时必须过滤或降级为不含问题正文的短通知，完整问题只留在任务中心。这是 Worker 投递侧的明确改动，不是只在 PRD 写“任务中心承载”。
- 任务中心继续显示 OPEN 交互；需要提醒时只发“有后台任务需要你确认，问我查看”的短通知，不含问题正文；用户问“任务怎么样了”时，Agent 用 `get_task` 展示 `pending_human`，再按需回答。
- 不引入 `/answer-task` 命令，不恢复 `/v1/human-routing` 普通文本分流。

代码落点见 [任务查询工具](../../../../apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py)、[Worker 任务详情](../../../../apps/agent-worker/src/muad_agent_worker/api/tasks.py)、[Worker 回答服务](../../../../apps/agent-worker/src/muad_agent_worker/application/human_interactions.py)、[Worker 恢复注入](../../../../apps/agent-worker/src/muad_agent_worker/worker/agentic_executor.py)。

## 4. 关键不变量与失败边界

1. 一个 Run 同时最多一个待答问题（记忆确认与 `ask_user` 共用一个挂起槽）。
2. 一个待答问题最多一条主动投递；同一交付身份重放沿用回执。
3. 一条入站消息最多消费一次；竞争回答只有一个成功，其余返回 `HUMAN_INPUT_CLOSED`。
4. 每次有效回答、取消、到期都有且只有一条回答/关闭事实；事实与中断状态同事务。
5. 无效回答不写 `USER_MESSAGE`、不消费中断、不触发模型调用。
6. 文本渠道不展示/不接受原始 option ID；WebChat 卡片继续使用 ID。
7. 取消/到期后的新消息不再被模型当成旧题答案；事实写不进去时整体回滚，读不到时按现有历史降级并留 warning/metric，不伪造回答事实。
8. 用户看到最终回答后的下一轮消息必须被受理：finalization 窗口用有界终态等待，真正 RUNNING/WAITING_TOOL 才拒绝；拒绝不写历史、不建 Run、不触发模型。
9. ASYNC Skill 参数不合法时不创建 ToolOperation/Task；所有可执行 Skill 必须有 `invocation_contract`。
10. 任务异常 Human 回答恢复同一个 Execution；终态不可复活；`answer_task` 与任务中心共用 CAS/幂等。

| 边界 | 预期 |
| --- | --- |
| 有效回答与取消并发 | 锁内只有一个赢家；输家返回已关闭，不写第二条事实。 |
| 发送已开始后问题被关闭 | 外部消息可能已送出；回答仍由锁内校验拒绝，重复投递不再发。 |
| 同一消息重投 | 幂等键命中原收据，不建第二个 Run、不二次消费。 |
| 连续两道题 | 第一题事实先落地；第二题使用自己的中断和题目，不复用第一题的 resolution。 |
| 记忆候选到期但 Run 仍等待 | 只允许普通新消息继续聊天；确认动作明确失败；模型看到 EXPIRED 事实。 |
| 取消/到期时没有可写的回答事实 | 记录 warning/metric 并回滚写入；读不到事实时降级为无 note 并留痕，不允许伪造“已回答/已关闭”。 |
| 用户看到回答后立刻发下一条 | 若 Run 在 finalization，短时等待终态后按新消息受理；不得返回 `RUN_BUSY` 让用户重发。 |
| 真正 RUNNING/WAITING_TOOL 时收到新消息 | 返回 `RUN_BUSY` 的“未处理，可重发或 /stop”提示；不写 `USER_MESSAGE`、不建 Run、不调模型；旧 Run 回答只归属旧请求。 |
| ASYNC Skill 缺参/非法参数 | preflight 返回 `ToolError`，不建 Operation/Task；用户在聊天里补齐后重试。 |
| 任务异常 Human 回答 | Worker 同一 CAS 恢复 Execution；终态/超时/取消拒绝；不新建 Task。 |

## 5. 性能验收

| 路径 | 结构约束 | 比较项 |
| --- | --- | --- |
| 企微普通消息 | Gateway 到 Runtime 从两次 HTTP 减为一次，Worker 待答查询从一次减为零。普通 Run 的 Runtime SQL 计数、模型调用次数、连接池和容量预算均不增加。 | 入站到受理、首个正文、成功吞吐。 |
| 有效与无效回答 | 快照查询与待答投影合并为一次 join/有界读取；有效回答复用既有续跑行锁，多一条同事务事实 insert 和一段有界上下文 note，不新增模型调用；无效回答在取凭据和写入前结束。 | 答案到恢复受理或纠正提示的延迟，凭据、模型调用与 SQL 次数、请求 token 增量。 |
| ASYNC Skill preflight | 复用本地 `validate_skill_invocation`，不新增 HTTP/DB/模型调用；非法参数在创建 Task 前结束。 | 参数到 ToolError 的延迟、Task 创建数、Worker 执行期失败率。 |
| 任务异常 Human | `get_task` 只在 `WAITING_HUMAN` 增加一次有界 interaction 查询；`answer_task` 复用既有 respond CAS，按需一次读写，不进入普通聊天路径。 | 任务详情延迟、回答到 QUEUED 的延迟、Task 重跑数。 |
| 企微首次提问和重试 | 唯一主动发送，提交后唤醒原泵，空闲轮询频率、投递并发及连接池上限沿用原配置。发送前校验是短查询，不在 HTTP 发送期间持有数据库连接；唤醒按唯一键点查，不扫全表。 | 挂起提交到企微可见的延迟、正常及突发积压时的成功吞吐、并发占用与队列积压。 |
| WebChat | 复用现有 SSE 和详情/提交端点。确认校验复用续跑行锁；详情与 SSE 只投影仍有效的卡片，已关闭卡由提交时的 closed 错误和一次详情刷新收敛。 | 正常聊天的受理、首帧、SSE 恢复及卡片可用延迟。 |

在同一隔离环境以当前代码为基线，固定 PG/Redis、服务资源、测试数据和可控模型/发送延迟，先预热，再用同样的并发与输入分布比较。记录 P50/P95、吞吐、错误率、HTTP/SQL 次数和池占用，重复运行确认结果在基线波动内且无可重复退化。首次提问需单独比较真实发送路径，以首个完整气泡可见时间计。自动回归固定请求和查询次数，耗时走独立对照压测。超过基线则在实现阶段定位泵唤醒、租约或发送瓶颈并修正。绝对截止时间、投递重试和并发以原配置为准。

自动回归要在同一测试里驱动 Runtime 挂起、企微 SSE 和持久投递，验证一条提问。覆盖绑定、幂等、编号/自然编号/唯一 label、多选、自定义、数字型 ID、普通文本只进聊天 Run、过期、并发、取消/到期上下文事实、ASYNC preflight、异常 Human 回答恢复和生产中的两条继续路径。真实客户端运行 [人工验收场景](wecom-run-human-input.scenarios.md)。

| 功能 | 人工场景 |
| --- | --- |
| FEAT-01 单一投递 | S-01、E-01、E-03 |
| FEAT-02 文本答题与纠错 | S-02、S-03、S-06、B-01、B-02、B-03 |
| FEAT-03 WebChat 卡片 | S-05、E-02、B-01、B-02 |
| FEAT-04 回答/关闭事实 | S-01、S-02、S-03、S-06、B-02、B-04 |
| FEAT-05 运行中消息不误答 | E-04、E-05 |
| FEAT-06 ASYNC Skill preflight | S-04、S-07、E-06 |
| FEAT-07 异常 Human 对话修复 | S-08、E-07 |

## 6. 规范与范围

| Spec | 设计落点 |
| --- | --- |
| `im/harness-im` | 通过后续 Task Spec Delta 更新将提问发到本条 ReplySession 的旧约定。写明企微持久链单一发送、等待事件的作用、普通文本只进聊天 Run；不把后台问题推到普通文本。 |
| `memory/harness-memory` | 完整候选、明确授权、来源身份、锁序与原子保存适用于两个通道；取消/到期也写可重放的关闭事实。 |
| `worker/harness-worker` · `api/harness-api` | 通过 Spec Delta 明确：所有可执行 Skill 必须有 `invocation_contract`；ASYNC Skill 触发前校验；聊天触发的 ASYNC SKILL 只在异常决策时使用 Human；任务详情暴露最小 `pending_human`；不引入 `/answer-task`。`answer_task` 复用 respond 的 CAS/幂等。 |
| `artifact/harness-skill` | 可执行 Skill 必须有 `invocation_contract`；缺失/非法在导入/激活期显式失败；纯指令/MCP-only 不需要契约。 |
| `frontend/harness-frontend` · `i18n/harness-i18n` | WebChat 沿用现有卡片、停止和会话恢复；任务中心保持现有 Human 回答；固定提示按 locale。 |
| `persistence/harness-data` | 新增 canonical event type 时同步 `canonical_event` history 部分索引的事件类型白名单；无新表，只做索引迁移。 |
| `test/harness-test` · `e2e/harness-e2e` | Task 声明定向测试和性能对照。人工真机验收独立记录。 |

方案复用现有表、索引、接口、状态机和进程预算。新增设计面限于：一条 `HUMAN_INPUT_RESOLVED` canonical 事件及 context note 和 history 部分索引迁移、ASYNC Skill preflight、任务详情 `pending_human`、`answer_task` 工具、提问投递唤醒及相应显示。没有新增模型调用，没有新增兼容写层，也没有保留隐式 human routing 或 `/answer-task`。
