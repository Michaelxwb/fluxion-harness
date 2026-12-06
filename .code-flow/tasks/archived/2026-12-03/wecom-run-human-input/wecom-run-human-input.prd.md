# PRD · 企微聊天 Run 的待确认与文本回答

> v0.8 · 2026-12-04 · 评审中

## 1. 文档控制

一个需求覆盖企微聊天 Run 的提问投递、文本回答、ASYNC skill 触发前校验/确认、任务异常 Human 交互的对话修复，以及 WebChat 确认卡回归。后续设计和计划评审以一个端到端 TASK 为目标。

v0.8 的最终口径：

- **所有会被执行的 Skill 必须有 `invocation_contract`**；纯指令 / MCP-only Skill 不执行，不需要调用契约。
- **对话触发的立即后台任务只有 ASYNC Skill**；自然语言创建的是定时任务 Draft（SKILL / AGENTIC / REMINDER），不是立即 ASYNC。
- ASYNC Skill 在创建 Task 前做契约 preflight；参数不合法不创建 Task，先让用户补齐/确认。
- 任务合法创建后，运行中只在异常决策时使用 Human 交互；用户可以在对话里查看并通过 `answer_task` 工具回答，不需要 `/answer-task` 命令。
- 定时任务运行时不注册 `ask_user`；参数在创建草稿前确认，用户确认 Draft 后生效。
- 聊天 Run 保留短时有界终态等待；看不到回答后的 finalization 窗口不误报 `RUN_BUSY`。
- 自动 follow-up 队列、`/answer-task`、隐式后台回答分流都不做。

v0.3 的 Agent 续跑上下文、答错后继续、放弃后恢复聊天仍是首要验收：用户的选择/回答、取消和到期必须成为可重放的 canonical 事实，模型续跑时必须知道“回答的是哪一题、选了什么”，不能靠猜。

本需求不更换模型。Agent 的体验差异来自上下文完整性、参数校验时机和归属判断。

评审重点：①回答/关闭事实是否足够让模型续跑；②ASYNC Skill 是否在创建 Task 前完成契约校验与确认；③异常 Human 交互能否在对话里安全修复；④普通文本是否只进聊天 Run；⑤事实事件、索引迁移和投递唤醒是否守住性能基线。

## 2. 背景与目标

用户看到提问后就能知道怎么答、怎么退出。第一次回复无效时，下一条回执给出可立即执行的操作。用户可以正确回答后续跑原 Run，也可以明确停止并继续聊天，两条路径都无需等到超时。

生产企微截图与导出包暴露了三类 Agent 级问题：

1. 同一问题被实时流和持久投递重复展示；
2. 严格选择题按模型生成的 option ID 校验，自然语言回答直接失败；
3. 用户回答或停止后，模型历史里没有“这一题已经回答/已经关闭”的事实，后续消息仍可能被当成旧题答案；
4. ASYNC Skill 参数必须在创建 Task 前校验；当前由 `reserve_operation` 的执行边界守卫承担，非法参数不创建 Task；
5. 运行中收到新消息被立即 `RUN_BUSY`，旧回答稍后到达，看起来像旧回答在回答新问题。

生产证据：

- 「请以后叫我 Bingo」产生两条内容相同的待保存提示，候选编号同为 `fee50fbf-1849-4ce3-9ccf-5421eb5dac32`。
- Run `78197a14-ba58-4c89-ac54-30f2e3702882` 成功调用 `ask_user` 后进入 `WAITING_INPUT`；用户用自然语言回答，连续收到「请求参数校验失败」；到绝对截止时间后失败，未创建任务。
- Run `48802741-c67a-41ba-9e73-982e749de5d3` 是成功的删除草稿 Run，没有中断；截图中的「当前会话还有其它进行中」是运行中/收尾窗口的新消息被 `RUN_BUSY` 拒绝，旧回答稍后到达。

### 2.1 代码评估

| 环节 | 当前代码与影响 |
| --- | --- |
| 挂起与投递 | 记忆确认和 `ask_user` 分别落不同类型的中断，然后都登记 `RUN_WAITING_INPUT`。企微同时经 Gateway 的 SSE 渲染提问正文，以及按中断身份持久登记 `HUMAN_QUESTION` 并主动发送，后一条链可脱离原回复流重试，造成同一问题两条消息。[`checkpoint.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/checkpoint.py) · [`human_question.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/human_question.py) · [`stream_renderer.py`](../../../../apps/im-gateway/src/muad_im_gateway/application/stream_renderer.py) · [`channel_notifications.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/channel_notifications.py) · [`message_delivery_pump.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_pump.py) |
| 回答目标 | 企微普通纯文本先经过 `/v1/human-routing` 和 Worker 的待答查询，仅在返回 `NONE` 后进入聊天 Run 入口。运行时发现 `WAITING_INPUT` 才走续跑。隐式后台分流可能把聊天回答交给后台任务；严格选择又按 option ID 校验，自然语言回答失败。[`inbound.py`](../../../../apps/im-gateway/src/muad_im_gateway/application/inbound.py) · [`human_routing.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/human_routing.py) · [`run_service.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_service.py) |
| 续跑上下文 | 续跑只把用户原文作为 `current_text`；解析出的选择只写在 `RunInterrupt.resolution_json`，不进入模型历史。现有 `resume_hint` 只服务记忆续接，普通 `ask_user` 没有等价的回答事实。模型只能靠上一次 tool call 参数猜“选 3”是哪一项，长对话、压缩或连续两题时容易答非所问。[`run_service.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_service.py) · [`executor.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/executor.py) · [`run_resume.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_resume.py) · [`memory_resume_queries.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/memory_resume_queries.py) |
| 取消与到期 | 取消和绝对到期只修改 Run 终态与中断状态，没有写“这一题已关闭”的 canonical 事实。模型历史里旧的 `ask_user` 仍然停留在 `waiting_for_user`，下一条新消息可能被当成旧题答案。[`run_service.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_service.py) · [`run_deadline.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_deadline.py) · [`context_builder.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py) |
| ASYNC Skill 参数 | 对话侧 `execute` 只有默认入口；`reserve_operation` 已在创建 ToolOperation/Task 前用共享 `guard_skill_invocation` 校验默认契约，`execute_skill` 不再重复。Worker 的 `SkillExecutionRouter.validate_input` 只覆盖 AGENTIC 分支；直接 SKILL 执行没有这道路由校验，执行期失败按确定性错误处理。[`operations.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py) · [`skill_tools.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py) · [`skill_router.py`](../../../../apps/agent-worker/src/muad_agent_worker/application/agentic/skill_router.py) |
| 任务异常 Human | Worker 的 `ask_user` 对立即任务仍注册；任务进入 `WAITING_HUMAN` 后，问题落在 TaskHumanInteraction。聊天侧 `get_task`/`list_tasks` 只返回 `TASK_SUMMARY_KEYS`，不带 `interaction_id`/问题/`input_schema`/截止时间；聊天没有 `respond` 工具。当前只有任务中心或 `/v1/human-routing` 能回答。[`task_tools.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py) · [`tasks.py`](../../../../apps/agent-worker/src/muad_agent_worker/api/tasks.py) · [`human_interactions.py`](../../../../apps/agent-worker/src/muad_agent_worker/application/human_interactions.py) |
| 后台任务边界 | 通过对话没有通用的“立即创建后台任务”功能；立即任务只有 ASYNC Skill。自然语言创建的是定时任务 Draft（SKILL/AGENTIC/REMINDER），定时任务不注册 `ask_user`，参数在创建草稿前确认，最终由用户确认 Draft 生效。[`run.py`](../../../../apps/agent-worker/src/muad_agent_worker/application/agentic/run.py) · [`snapshot.py`](../../../../apps/agent-worker/src/muad_agent_worker/application/agentic/snapshot.py) · [`task_tools.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py) · [`operations.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py) |
| 退出等待 | Gateway 在普通消息分流前处理 `/stop`，Runtime 按入口与线程停止当前聊天 Run。`/new` 会切换会话指针，旧 Run 仍按自身生命周期运行。退出当前等待的主路径复用 `/stop`。[`inbound.py`](../../../../apps/im-gateway/src/muad_im_gateway/application/inbound.py) · [`run_service.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/run_service.py) |
| WebChat | 卡片实时从事件更新，也可从会话详情恢复，提交时携带原 Run 与确认身份。Runtime 当前对普通 `HUMAN_INPUT` 只检查是否存在待答中断，未逐项核对卡片身份；回答事实也没有进入模型历史。[`webchat_service.py`](../../../../apps/im-gateway/src/muad_im_gateway/application/webchat_service.py) · [`webchat_history.py`](../../../../apps/agent-runtime/src/muad_agent_runtime/application/webchat_history.py) · [`ConfirmationCard.tsx`](../../../../apps/console-platform/frontend/src/modules/webchat/components/ConfirmationCard.tsx) |

## 3. 用户与场景

| ID | 用户故事 |
| --- | --- |
| US-01 | 作为企微用户，我希望看到一条完整提问，答错时知道该怎么重试，想换话题时可以直接退出等待。 |
| US-02 | 作为 WebChat 用户，我希望刷新或重连后仍能回答或停止原 Run，旧卡片和重复提交不会影响下一次提问。 |
| US-03 | 作为使用 ASYNC Skill 或定时任务的用户，我希望参数在触发前校验/确认，异常时能在对话里查看并回答，不需要记住新命令。 |

## 4. 功能需求

**FEAT-01 · 企微待确认正文单一投递**（P0，US-01）

- [ ] 记忆确认和 `ask_user` 每次挂起都只产生一条正常的企微提问。由持久投递链发送完整正文，Gateway 的实时流保留已输出的正文，停止执行计时并正常收尾。
- [ ] 原回复流关闭或重连后仍可投递待答问题。同一交付身份的重放沿用已有回执。发送前已知中断被回答、取消或过期时，停止交付该提问。发送结果未知时按现有投递规则处理。
- [ ] 记忆提示展示完整候选、确认方式和 `/stop`，普通提问展示题目、按持久化顺序编号的候选、输入说明和 `/stop`。文本渠道不展示原始 option ID。验收最长受支持输入，保证关键信息和回复方式完整可读。

**FEAT-02 · 企微文本答题与纠错**（P0，US-01）

- [ ] 记忆确认使用「确认」或「拒绝」，附候选编号时精确核对。确认原子保存一次，拒绝只关闭该候选并续跑。
- [ ] 普通提问的解析按加法顺序执行：`选 3`、`第3个`、裸 `3` 按展示顺序映射；唯一精确的选项 label 也接受；原始 option ID 只用于 WebChat 卡片提交，不作为文本回答的常规入口。多选接受多个不同编号，支持中英文逗号和换行；多选与自定义并存时，编号 token 作为选择，另起一行 `答 <文本>` 作为自定义。
- [ ] 无选项时直接输入文本即为答案。`allow_custom` 为真时，非选项文本直接作为自定义回答；只有裸数字既可能是选项序号、又可能是自定义文本时，才要求 `答 3`。`allow_custom` 为假时，选项外文本返回纠错，不消费中断。
- [ ] 首条提问即说明答案格式和退出方式。第一次无效回答的回执说明当前在等什么，给出当前题目的有效选项、可直接照发的示例和 `/stop`；原问题在有效期内仍可回答。
- [ ] 无效回答不写入 Run 历史、不消费中断、不触发模型调用。纠错回执在触发它的那条消息下回复，不重新走问题的主动投递。
- [ ] 用生产案例分别验收两条恢复路径。严格单选收到「在 mssp 平台查询 建长任务」后给出可操作回执，用户发送正确编号即续跑原 Run。另一次发送 `/stop` 后收到停止确认，待答关闭，接着发「列一下平台的 session」能在同一会话建立新 Run。
- [ ] 普通文本只属于聊天 Run；本需求不引入 `/answer-task`，也不恢复隐式后台回答分流。
- [ ] 同一条消息重投只消费一次；普通聊天和已有命令仍按原入口行为运行。
- [ ] 提问未能送达时，若用户随后发消息且当前渠道可回复，告知当前等待的题目以及回答或退出的方法，避免首次看到的反馈只有通用参数错误。

**FEAT-03 · WebChat 确认卡与回答身份**（P0，US-02）

- [ ] 记忆和普通提问均从实时事件与会话详情恢复同一张卡。单选、多选、自由文本按原语义提交。等待期间可用现有停止入口，停止后同一会话恢复正常发送。
- [ ] 从旧卡片或错误身份提交时，答复不会消费同 Run 的下一份待确认。重复提交按既有幂等规则回放，竞争请求最多产生一次有效续跑。保留原有用户、Agent 和会话访问范围。
- [ ] 有效回答、停止和到期都产生 FEAT-04 的回答/关闭事实；WebChat 卡片清理不依赖额外轮询。

**FEAT-04 · Agent 续跑上下文与关闭事实**（P0，US-01、US-02）

- [ ] 每次有效回答在同一事务内写一条 canonical 回答事实，包含题目、解析后的选择（编号、label、ID）或自定义文本。模型历史必须能重放该事实，不能只看到 `选 3` 这类原始命令。
- [ ] 取消和到期同样写关闭事实，`MEMORY_CONFIRMATION` 与 `HUMAN_INPUT` 一致。模型能区分“旧问题已回答/已关闭”和“这是新请求”，不把停止后的新消息当成旧题答案。
- [ ] 回答/关闭事实只进入模型上下文，不改变用户可见历史；事实以引用形式紧邻真实用户消息，保持请求以 user 结尾，不合成 assistant 消息。
- [ ] 同一 Run 同时最多一个待答问题；同一问题最多一条主动投递、最多消费一次。第二个挂起请求显式失败，不能出现“模型以为问过、用户从没看到”的问题。
- [ ] 事实写入失败时整体回滚，不留下“已消费但没有回答事实”的中断；上下文读取失败按现有历史降级并保留 warning/metric，不静默吞掉。

**FEAT-05 · 运行中消息不误答**（P0，US-01）

- [ ] 用户看到最终回答时，下一轮消息必须能被受理。若 Run 正在 finalization（最终正文已输出、`RUN_COMPLETED` 尚未提交），新消息通过有界、短时的终态等待后进入受理；不能返回 `RUN_BUSY` 让用户重发已经看到回答的那一轮。
- [ ] 用户可见的“回答完成”以 Run 终态或待答问题为准；流式中间正文不能被呈现为已完成回答。真正 RUNNING/WAITING_TOOL（仍有模型或工具工作）时，新消息不得被当成待答问题的答案，也不得启动第二个 Run。
- [ ] 旧 Run 的最终回答仍绑定它自己的原始请求，不把新消息写入旧 Run 历史，也不让旧回答看起来像新消息的回答。
- [ ] IM 新消息路径使用专门的活动提示，用简单直白的话说明“上一条还在处理，这条暂未处理；稍后回复可能和新问题无关”，并给出稍后重发或 `/stop` 停止的操作。文案不能承诺一定有下一条回答；通用 `RUN_BUSY` 错误码保持简短。
- [ ] 终态等待必须有界，不持有数据库行锁或连接等待网络；超过等待预算仍活跃时按“未处理”拒绝。自动排队/跟随后续不在本需求范围。

**FEAT-06 · ASYNC Skill 触发前契约校验与确认**（P0，US-03）

- [x] 所有会被执行的 Skill 必须有 `invocation_contract`；纯指令 / MCP-only Skill 不执行，不需要契约。缺失或非法契约在 Skill 导入/激活期显式失败，不进入可执行目录。
- [x] 对话触发的 ASYNC Skill 在创建 ToolOperation/Task 之前，由 `reserve_operation` 按默认入口的 `invocation_contract` 校验 `input` / `argv`。缺参、类型错、枚举错时返回可执行的 `ToolError`，不创建 Operation/Task。
- [ ] 参数不合法时先让用户在聊天里补齐；校验通过后，Agent 展示解析后的参数摘要并请用户确认。确认通过才调用 `execute`。确认是 prompt/tool description 行为，不额外引入服务端确认令牌。
- [x] ASYNC 默认入口契约在 `reserve_operation` 执行边界校验；Worker `SkillExecutionRouter.validate_input` 只覆盖 AGENTIC 分支；直接 SKILL 执行期非法参数确定性失败，不再用 `ask_user` 补参数。
- [ ] 定时 SKILL 沿用 Draft/Admission 的契约校验；运行时不注册 `ask_user`。定时 AGENTIC/REMINDER 不要求 Skill 调用契约，按 Draft/Admission 的字段规则校验。

**FEAT-07 · 任务异常 Human 交互的对话修复**（P0，US-03）

- [ ] 对聊天触发的 ASYNC SKILL，Worker `ask_user` 只保留给运行中无法预先知道的异常决策；缺参/非法参数在 FEAT-06 已拦截，不得进入 `WAITING_HUMAN`。
- [ ] `get_task` 在 `WAITING_HUMAN` 时返回最小 `pending_human`：`interaction_id`、问题、`input_schema`、截止时间；`list_tasks` 返回 `status`（`WAITING_EXTERNAL` 另带 `wait_kind`）供定位。只暴露 OPEN 交互，不返回回答正文、密钥或内部载荷。
- [ ] 聊天 Agent 可以按用户请求展示当前问题，并在用户自然回答后调用新增的 `answer_task` 工具；Runtime 调 Worker `/internal/human-interactions/{interaction_id}/respond`，与任务中心共用同一 CAS、幂等和回答台账。
- [ ] 回答成功后恢复**同一个 Execution**：`interaction OPEN→RESOLVED`、`execution WAITING_HUMAN→QUEUED`、`lease_epoch+1`、`resume_count+1`，从原 checkpoint 继续，不新建 Task、不重跑已完成步骤。
- [ ] 任务已取消、超时或终态时回答必须显式拒绝，不能复活；回答不符合冻结 `input_schema`、owner/agent 不匹配、不同答案重复提交分别返回稳定错误。
- [ ] 不引入 `/answer-task` 命令，不恢复 `/v1/human-routing` 普通文本分流，不把完整后台问题主动推到企微。任务中心继续作为兜底；需要提醒时只发不含问题正文的短通知。
- [ ] 同一 Run 同时最多一个待答问题；异常 Human 回答与聊天 Run 的等待互不混用。

## 5. 非功能需求

- **NFR-REL-01** 投递可重试与回答可重放均使用原有稳定身份。待答、发送成功和已回答可分别对账。日志和测试用 Run、中断、Task、interaction 及交付身份关联事实。
- **NFR-REL-02** 有主动投递能力的入口，一个待答问题最多一条主动投递；同一问题只允许一次有效消费和一条回答/关闭事实；三者与中断状态在同一事务边界内保持一致。
- **NFR-REL-03** 终态等待不持有数据库锁/连接，不提前写用户消息或建 Run；Run 到达终态后按正常受理。真正 RUNNING/WAITING_TOOL 的拒绝不写用户消息、不建 Run、不触发模型调用。
- **NFR-REL-04** ASYNC Skill 参数非法时不得创建 ToolOperation/Task；任务异常 Human 回答与任务中心共用同一 CAS、幂等和恢复边界，回答不能复活终态。
- **NFR-PERF-01** 企微普通消息只提交一次聊天 Run，不再为每条消息查询 Worker 待答；无效回答在取模型凭据和写入用户消息前结束；等待路径的校验、投递和上下文重建都有界。
- **NFR-PERF-02** ASYNC preflight 使用本地契约校验，不新增网络/DB/模型调用；`answer_task` 只在异常 Human 交互被用户触发时读写，不影响普通聊天路径。
- **NFR-SEC-01** 按租户、用户、Agent、会话、Task 和 interaction 核验回答目标。保留记忆候选的完整性、版本、授权及有效期校验。固定提示按回复语言从消息目录取值。
- **NFR-I18N-01** 用户可见固定文案按回复 locale 从消息目录取值；模型上下文的回答/关闭事实使用固定前缀和原始题目/选项，不参与用户文案本地化。

## 6. 范围与边界

本需求覆盖：

- 企微聊天 Run 的提问投递与文本回答；
- Agent 回答/关闭事实；
- 运行中消息的显式未处理提示与短时终态等待；
- ASYNC Skill 触发前契约校验与确认；
- 任务异常 Human 交互的对话查看与 `answer_task` 修复；
- WebChat 聊天 Run 的确认卡回归。

不覆盖：

- 通过对话创建非 Skill 的立即后台任务（当前没有这个能力）；
- 定时任务运行中提问（定时任务不注册 `ask_user`）；
- 自动 follow-up 队列；
- `/answer-task` 命令或隐式后台回答分流；
- 企微原生交互卡、跨通道会话共享、任务中心页面改造。

前置假设：同一会话同一时刻最多一个活跃聊天 Run；立即后台任务只有 ASYNC Skill；所有可执行 Skill 有 `invocation_contract`；WebChat 使用现有卡片和任务中心。

## 7. 风险、验收与待设计项

- **Skill 契约覆盖**。所有可执行 Skill 必须有契约；缺失/非法在导入/激活期失败。存量 Skill 需要补齐契约，不做静默跳过。
- **Preflight 一致性**。Runtime preflight 与 Worker 执行期校验必须共用同一 `validate_skill_invocation` / `_guard_invocation` 语义；不得各写一套 schema，避免漂移。
- **确认边界**。确认由 prompt/tool description + 聊天 `ask_user` 保证；参数正确性由 preflight 硬保证。若产品要求“模型绝对不能跳过确认”，需另立 prepare/confirm token 需求。
- **异常 Human**。只对合法创建的 ASYNC SKILL 保留；`pending_human` 只暴露 OPEN 最小字段；回答与任务中心共用 CAS/幂等；终态不可复活。
- **运行中消息**。finalization 等待有界；真正 RUNNING/WAITING_TOOL 仍拒绝并说明未处理；不让旧回答看起来像新回答。
- **性能**。preflight 本地校验；`answer_task` 按需；不新增队列/表/模型调用；事实事件与索引迁移有界。
- **回归证据**。自动测试覆盖契约校验、参数错误不建 Task、确认、异常 Human 回答恢复、终态拒绝、幂等、单投递、编号/多选/自定义、数字型 ID、finalization 等待和 `RUN_BUSY` 文案。真机企微复测生产场景，WebChat 用真实浏览器复测。

## 8. Existing Spec Constraints

| Spec | 对范围和验收的影响 |
| --- | --- |
| `im/harness-im#RULE-012`、`im/harness-im#RULE-015` | 正文固定提示本地化，交付与执行独立对账。现有「待确认事件完整投递到本条 ReplySession」约定需通过 Task Spec Delta 改为：有持久出站能力的入口只由 Runtime 投递泵按稳定键发送，SSE 只停段；普通文本只进聊天 Run。 |
| `memory/harness-memory#RULE-memory-001`、`memory/harness-memory#RULE-memory-002` | 保留真实用户明确确认、完整候选和原子记忆写入；取消/到期也必须有可重放的关闭事实。 |
| `worker/harness-worker` | 需通过 Spec Delta 明确：所有可执行 Skill 必须有 `invocation_contract`；ASYNC Skill 触发前校验；聊天触发的 ASYNC SKILL 只在异常决策时使用 Human；任务详情暴露最小 `pending_human`；不引入 `/answer-task`。 |
| `artifact/harness-skill` | 可执行 Skill 必须有 `invocation_contract`；缺失/非法在导入/激活期显式失败，不进入可执行目录；纯指令/MCP-only Skill 不执行，不需要契约。 |
| `api/harness-api#RULE-api-001`、`api/harness-api#RULE-api-002`、`api/harness-api#RULE-001` | 回复使用稳定错误码和标准幂等语义；`RUN_BUSY` 的 IM 提示说明上一条还在处理、这条暂未处理；`answer_task` 复用 respond 的 CAS/幂等；定时草稿仍走自身的显式确认。 |
| `persistence/harness-data` | canonical event 新增类型需同步 history 部分索引的事件类型白名单；不新增表。 |
| `frontend/harness-frontend`、`i18n/harness-i18n` | WebChat 复用现有卡片、停止和会话恢复；任务中心保持现有 Human 回答；固定文案按 locale。 |
| `test/harness-test`、`e2e/harness-e2e` | 定向声明测试覆盖代码回归、契约 preflight、异常 Human、上下文事实和性能对照。真实浏览器和企微验收按场景文档独立执行。 |
