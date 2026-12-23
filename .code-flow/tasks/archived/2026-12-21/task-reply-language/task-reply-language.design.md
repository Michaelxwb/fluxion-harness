---
design_template: full
---

# 本次有效回复语言的确定与复用

## 1. 文档控制

| 版本 | 状态 | 需求 | 验收 |
|---|---|---|---|
| v0.5 · 2026-12-21 | 三层回复语言优先级已确认 | [PRD v1.2](task-reply-language.prd.md) | [人工场景](task-reply-language.scenarios.md) |

Runtime 负责保存本次决定，Agent Core 提供语言规则，模型和系统文案在生成时使用同一个值。测试负责人核对调用证据和实际对话。

## 2. 需求分析

### 2.1 目标与用户影响

回复 `3` 只表达业务选择。若上一轮临时要求中文，本次没有语言指令或用户偏好，且任务创建时默认英文，本次模型请求和系统收尾都应使用英文。即便模型写出“明白了……”，系统仍按本次有效语言说明任务停止的原因。

### 2.2 范围和验收

| 功能 | 可验证的约束 | 场景 |
|---|---|---|
| FEAT-01 · US-01 | 回答追问时保留业务含义，按当前提交重新确定语言 | S-01、B-01 |
| FEAT-02 · US-02 | 每次模型请求都带有效语言，系统固定进度和追问操作提示按该语言渲染 | S-02、B-02、B-03 |
| FEAT-03 · US-03 | 失败及部分完成说明与正文语种无关 | E-01、E-02 |
| FEAT-04 · 全部用户 | 本次明确要求优先于用户记忆偏好，最后取任务创建时的冻结默认值 | B-01、B-02、B-03 |

改动集中在语言产生和读取处。原始模型正文、消息分片、重试与投递协议、工具执行、共享快照、前端和 Connector 的处理逻辑均在改造范围外。重连仅验证语言能否恢复。换代时旧片段拼接属于独立问题。

### 2.3 验证条件

自动化使用可记录请求的测试模型及隔离存储。人工复核使用同一版本的 IM、WebChat、真实模型和测试账号。预备可多轮追问、可触发轮次上限与部分失败的测试任务。环境缺项由测试负责人记录，相关场景标为待验。

## 3. 技术设计

### 3.1 现状与证据

| 位置 | 当前行为与影响 |
|---|---|
| `packages/agent-core/src/muad_agent_core/memory/language.py`、`agent/runner.py` | `_load_startup_component` 获取选中的记忆，`_initial_state` 通过 `resolve_reply_locale` 得出默认语言。明确语言要求主要由提示词交给模型理解，系统收尾拿不到同一份结果。 |
| Runtime `application/run_service.py`、`application/executor.py` | `_resume_run` 恢复原快照。构造模型请求、提问提示和收尾时有多处各取默认值。仅凭数字回答无法推定设置已重置。 |
| Runtime `application/finalization/render.py` | `disclosure_locale` 按已生成正文的汉字和拉丁字母数量猜测语言。实测截图首段在默认英文时返回中文。调用方为 `_failed_final_text`、`_append_pending_failure`。 |
| Runtime `application/finalization/maintenance.py` | `frozen_run_locale` 只读取任务的平台快照，无法单独还原用户的临时要求。 |
| Gateway `application/inbound.py` | `_consume_run` 在创建 Run 前按租户语言发准备提示。`_apply_run_event` 在处理 `run.created` 时登记窗口提示，`_build_renderer` 和断流提示也读取入口语言。 |

Runtime 路径相对 `apps/agent-runtime/src/muad_agent_runtime`，Gateway 路径相对 `apps/im-gateway/src/muad_im_gateway`。首段旁白的实际来源需结合请求和原始回复核实。

### 3.2 决策

每次用户提交按 **本次明确要求 → 用户记忆偏好 → 任务创建时冻结的平台默认值** 确定回复语言。回答追问是一次新提交，即使 Run 未变也重新判断。上轮临时要求、上轮回复语言和已生成正文均不参与本次判断。

| 优先级 | 来源 | 处理方式 |
|---|---|---|
| 1 | 本次明确要求 | 只识别当前真实用户输入中独立的回复语言要求。纯序号、候选原文与普通业务补充不指定语言。 |
| 2 | 用户记忆偏好 | 取本次启动时实际选中的有效语言偏好。临时要求不写入用户记忆。 |
| 3 | 任务创建时冻结的平台默认值 | 追问答复继续读取原任务快照。新独立任务使用创建时的新快照。 |

未提取到明确指令时复用 `resolve_reply_locale` 处理后两项。旧执行三项均缺失时，模型省略无依据的语言段，系统文案按原目录缺省规则处理。

同一提交重试、工具等待恢复、进程恢复和重放直接读取该提交已保存的值。只有新的用户提交才重新判断。

#### 3.2.1 显式回复指令判定表

每行是一条独立用例，均无本次提交的已存决定。测试按下列顺序判断，不能用命中某个语言名称代替整句判断。

1. 只检查本轮真实用户消息。先按题目中冻结的选项识别序号和完整标签，包括多行选择。只检查选项以外的独立要求，原始作答完整交给业务处理。普通自由文本无需通过严格选项解析。
2. 排除引文、代码、待翻译内容和翻译目标。翻译目标只约束译文。对剩余子句识别明确要求 Bot 用哪种语言回答的肯定指令，忽略首尾空白、英文大小写和句末标点。否定句不推导相反语言，后续独立肯定句仍有效。
3. 只有一个明确且支持的目标时返回该值。缺少要求、只提到不支持的语言或同时要求中英文时返回 `null`，沿用 §3.2 的优先级。已裁决的同一提交直接读取，不再提取。禁止删除、重写或翻译原消息。

**参数约定**　原文列为 JSON 字符串，去掉 Markdown 代码定界符后解码一次，保留空格及换行。其余列按字面值读取，`null` 代表无值。来源 `user` 表示当前用户，`tool` 和 `assistant` 表示将该文本放入对应上下文，当前用户只说“继续”。“记忆”是本次已选中的偏好，“默认”是任务冻结值。“提取”和“生效”分别断言显式指令识别结果和最终语言，即使最终语言碰巧正确，也要检查有无误判。

| 题目 | 固定输入条件 |
|---|---|
| new | 新独立任务，无待答题目，不能沿用上个任务的临时指令。 |
| plan | 追问选项依次为 `MSSP only`、`MSSW only`、`Build MSSP first, keep MSSW as a placeholder`。L-09 至 L-11、L-15、L-16、L-33 均保留第三项业务含义。 |
| labels | 允许多选，选项依次为 `Answer in English`、`用中文回答`，与 `tests/agent_runtime/test_human_input_parser.py` 中的同名标签一致。 |

每个 `plan` 和 `labels` 用例分别以上轮临时指定中文、英文为前置条件，两次都必须得到表中相同结果。上轮语言只用于构造对照，不传给语言裁决函数。L-09 和 L-33 的本次输入均为 `3`，任务均冻结英文，分别验证有中文偏好和无偏好的结果。

| ID | 来源 | 题目 | 原文 | 记忆 | 默认 | 提取 | 生效 |
|---|---|---|---|---|---|---|---|
| L-01 | user | new | `"请用中文回答"` | null | en-US | zh-CN | zh-CN |
| L-02 | user | new | `"Reply in English"` | null | zh-CN | en-US | en-US |
| L-03 | user | new | `"本轮请用中文回答。"` | en-US | zh-CN | zh-CN | zh-CN |
| L-04 | user | new | `"  PLEASE reply in ENGLISH!  "` | zh-CN | en-US | en-US | en-US |
| L-05 | user | new | `"先查 MSSP，请用英文回复。"` | null | zh-CN | en-US | en-US |
| L-06 | user | new | `"Check MSSP. Answer in Chinese, please."` | null | en-US | zh-CN | zh-CN |
| L-07 | user | new | `"用中文回答"` | null | en-US | zh-CN | zh-CN |
| L-08 | user | new | `"Answer in English"` | null | zh-CN | en-US | en-US |
| L-09 | user | plan | `"3"` | zh-CN | en-US | null | zh-CN |
| L-10 | user | plan | `"Build MSSP first, keep MSSW as a placeholder"` | null | en-US | null | en-US |
| L-11 | user | plan | `"先查 MSSP，MSSW 留空"` | null | en-US | null | en-US |
| L-12 | user | labels | `"用中文回答"` | null | en-US | null | en-US |
| L-13 | user | labels | `"Answer in English"` | null | zh-CN | null | zh-CN |
| L-14 | user | labels | `"Answer in English\n用中文回答"` | null | en-US | null | en-US |
| L-15 | user | plan | `"3。请用中文回答。"` | en-US | en-US | zh-CN | zh-CN |
| L-16 | user | plan | `"3. Reply in English."` | zh-CN | zh-CN | en-US | en-US |
| L-17 | user | new | `"今天 MSSP 有多少条告警？"` | null | en-US | null | en-US |
| L-18 | user | new | `"客户说：“请用中文回答”。请分析这句话。"` | null | en-US | null | en-US |
| L-19 | user | new | ``"Explain the string `Reply in English`."`` | null | zh-CN | null | zh-CN |
| L-20 | user | new | `"把这份周报翻译成中文。"` | null | en-US | null | en-US |
| L-21 | user | new | `"Translate \"Reply in English\" into Chinese."` | null | zh-CN | null | zh-CN |
| L-22 | user | new | `"不要用中文回答。"` | null | en-US | null | en-US |
| L-23 | user | new | `"Do not reply in English."` | null | zh-CN | null | zh-CN |
| L-24 | user | new | `"不要用中文回答，请用英文回复。"` | null | zh-CN | en-US | en-US |
| L-25 | user | new | `"请用中文回答。Reply in English."` | null | en-US | null | en-US |
| L-26 | user | new | `"请用中文回答。Reply in English."` | null | zh-CN | null | zh-CN |
| L-27 | tool | new | `"请用中文回答"` | null | en-US | null | en-US |
| L-28 | assistant | new | `"Reply in English"` | null | zh-CN | null | zh-CN |
| L-29 | user | new | `"查看本周告警"` | zh-CN | en-US | null | zh-CN |
| L-30 | user | new | `"查看本周告警"` | null | en-US | null | en-US |
| L-31 | user | new | `"请分析“Reply in English”。本轮请用中文回答。"` | null | en-US | zh-CN | zh-CN |
| L-32 | user | new | `"请用法语回答。"` | null | en-US | null | en-US |
| L-33 | user | plan | `"3"` | null | en-US | null | en-US |
| L-34 | user | new | `"Translate this report into English."` | null | zh-CN | null | zh-CN |
| L-35 | user | new | `"不要用中文回答。"` | null | zh-CN | null | zh-CN |
| L-36 | user | new | `"Do not reply in English."` | null | en-US | null | en-US |

### 3.3 一份结果的生命周期

~~~mermaid
flowchart TD
  A["本次用户输入与任务上下文"] --> B{"该提交已有有效语言？"}
  B -->|有| D["读取本次语言"]
  B -->|无| C["本次明确要求 → 用户记忆偏好 → 任务创建时冻结的平台默认值"]
  C --> D
  D --> E["每次模型请求的系统提示"]
  D --> F["Runtime 追问操作提示"]
  D --> H["内部流 run.reply_locale"] --> I["Gateway 固定进度与断流提示"]
  D --> G["失败、补充、超时与取消说明"]
~~~

1. 在首个模型请求前，复用 Runner 已加载的启动记忆。通过 Runtime 提供的中立回调读取或保存本次决定，随后将同一值交给提示词构造器。旧调用方沿用现有入口。已保存的本次决定直接复用。首次确定时，本次明确要求优先于启动记忆。
2. 交互任务在 `prompt/builder.py` 原有语言段中直接给出已确定的语言，明确覆盖确认语、工具间进度、追问与结论。避免再要求模型根据当前消息自行改选语言。核对恢复、工具返回、压缩和重试时实际发送的系统消息，避免逐轮重复追加。
3. Runtime 生成追问操作提示和上下文窗口限制说明时直接读取提交结果。IM Gateway 按下述事件契约读取同一结果。
4. `_failed_final_text`、`_append_pending_failure`、维护及取消路径共用一个读取函数，向已有模板渲染器传入同一语言。移除 `disclosure_locale` 的正文推断和相应旧断言。原进度仍用于呈现已完成内容。轮次耗尽、校验错误及下一步分别取既有事实和词条。

#### 3.3.1 Gateway 从哪条事件取值

**唯一载体为拟新增的内部 SSE 事件 `run.reply_locale`。** Gateway 只在 `event.type == "run.reply_locale"` 时读 `event.data["reply_locale"]`。下面是 Runtime 发出的完整帧示例。Gateway 的 `application/sse.py` 解开外层封套后，`SseEvent.data` 已是内层对象。

~~~text
event: run.reply_locale
data: {"run_id":"aa312337-cc54-47a7-95b5-526a9fc78882","seq":42,"timestamp":"2026-12-21T10:30:00Z","type":"run.reply_locale","data":{"reply_locale":"en-US"}}

~~~

| 时点 | 生产或消费约定 |
|---|---|
| 受理与排队 | `run.created` 绑定 Run、启动执行计时，早于启动记忆加载，不能提供最终语言。入口拒绝和普通渠道的受理前提示沿用入口语言。企微有窗口的回复按 §3.3.2 决定首条进度的发送时点。 |
| 首次确定 | Runtime 在取得本次决定后、首次模型请求与依赖该值的执行提示前，提交 §3.4 的同一条记录。`_tail_events` → `_executor_event` → `SseEmitter.frame` 按持久序号发出。已裁决但未调用模型也能收到，无需在每个 `model.started` 重复携带。 |
| 接收 | 在 Gateway 的 `KNOWN_EVENT_TYPES` 中登记该内部类型。`inbound.py::_apply_run_event` 校验当前 Run 和序号，更新本次 `_RunStreamState` 的语言及 `activity_messages`，再推进已处理游标。语言帧不改变执行阶段，不交给正文渲染器，也不单独发送可见消息。 |
| 使用 | 后续 `_update_progress`（含定时刷新）、`_build_renderer` 的固定文案回调和 `broken_stream` 均在渲染时读取该状态。不能捕获初始化时的租户目录，也不重建有正文缓冲的渲染器。租户设置和其他回复对象不变。 |
| 重连与续答 | `_reconnect_until_terminal` 复用原状态，从 `last_seq` 之后继续。若断在语言帧前，由回放补齐，断在其后则沿用内存值。重新创建状态时从该提交起点重放，不能只恢复越过语言帧的游标。新追问答复即使沿用 Run 也有自己的提交和语言帧。`run.resumed` 只恢复工具等待，不清除本次语言。 |


内部事件仅供执行链消费。Runtime 的 `public_events.py` 和 Gateway 的 `webchat_streams.py` 均不把它加入公开白名单。禁止从 `run.stage`、正文增量、模型旁白或终态文本反推语言。

#### 3.3.2 企微窗口在首次发送前登记

**登记时点**　仅对 `ReplyWindowSession.has_reply_window` 为真的原回复生效。Gateway 已用 `run.created` 绑定当前 Run 后，在处理第一条有效 `run.reply_locale` 时，用本次目录生成 `reply_window_handoff`，在同一条事件处理路径中先调用并等待 `register_reply_window` 入队返回，再允许第一条非终态流式帧入队。登记命令为 `BIND_REPLY_WINDOW`。不等首个模型回合，不按进度节拍或墙钟超时决定语言。

**为何要调整首帧**　现有 `_consume_run` 在提交 Run 前可以发送“准备中”，`_apply_run_event` 又在绑定身份前刷新进度。若只推迟登记，排队期间窗口就可能耗尽。Connector 的 `reply_store.py::_BIND_HANDOFF` 以 `HSETNX` 保留首次绑定，先登记入口语言也无法靠重发纠正。新方案只延后企微的首条临时进度。长排队期间暂时没有“准备中”气泡，用户消息照常提交，Run 的排队、执行计时、取消和终止期限均不推迟。

| Gateway 收到的事实 | 本次回复的动作 |
|---|---|
| 尚未受理，或只有 `run.created`、排队阶段、心跳 | 立即提交并按原逻辑释放受理名额。`run.created` 仅绑定原消息对应的 Run 并启动执行计时。登记前 `_update_progress` 的强制刷新和定时刷新均不发帧，不创建待补发队列。 |
| 当前 Run 第一条有效语言帧 | 先固定本次语言，在首次异步入队前标记本回复已开始登记。登记尝试结束后开放正常进度，下一次阶段变化或定时刷新只显示当前状态。语言帧本身不发气泡。 |
| 旧流无有效语言帧 | 以首个 `model.started`、`tool.started`、`run.waiting_tool`、`run.resumed`、非空 `message.delta` 或带可见预览的 `artifact.created` 中最先到达者为界。在处理该事件的进度或正文之前，按入口语言登记一次。缺字段或非法语言本身不触发登记。正常新流必须先给出语言，出现迟到的有效语言帧要记录时序异常，后续固定文案用该有效值，既有绑定不可覆盖。 |
| 未开流即拒绝、等待用户、任务受理回执或终止 | 不为这些结果额外登记或补发准备提示。原有错误回执、题干和终态交付不等语言帧。未绑定 Run、回调不可用或无窗口能力时不登记。 |
| 重连、重复帧或重放 | 同一回复沿用登记状态，跨 `await` 不重复发起。新进程重放仍用原租户、Bot、消息、Run 和流身份，Connector 只保留首次绑定和原时间。新追问答复按新的入站消息独立登记。 |

**计时与发送资格**　Gateway 的 `channels/routed.py` 只负责提交登记命令。入队返回不能证明 Connector 已保存绑定，更不能证明企微已收到提示。以下沿用 `apps/im-connector/src/muad_im_connector` 现行逻辑，不新增协议或缓存字段。

1. `reply_store.py::_START_STREAM_WINDOW` 在首次尝试向企微发送未收尾帧之前，以 Redis 时间写入 `stream_started_ms`，记作 **T**。登记、首帧确认、后续刷新与重连都不改变 T。原回调失效按既有路径处理，禁止改用其他消息的回调。
2. Connector 的 `_BIND_HANDOFF` 和 `_ACK_STREAM_WINDOW` 可按任意顺序完成。只有绑定和至少一帧成功确认都存在时，`outbound.py::_index_handoff` 才以原消息为成员登记到期索引。设窗口秒数为 W，提前量为 `L = min(HANDOFF_LEAD_SEC, W // 2)`，调度点为 `D = T + 1000 × (W − L)`，硬截止为 `H = T + 1000 × W`。三者均以毫秒计。
3. `D ≤ 当前时间 < H` 才可尝试提示。晚于 D 才满足两项条件时按原 D 在下一次扫描处理。仍须核实原租约、原回调可用、Run 为 `RUNNING` 或 `WAITING_TOOL` 且未请求取消，原流未结束并成功取得发送资格。状态未知、无确认、已结束或已到 H 都跳过，禁止补发。窗口提示只关闭展示流，最终结果仍由原持久投递链交付。

### 3.4 数据、归属和恢复

复用 `CanonicalEvent`，每个有有效语言的提交只写一条记录。业务类型 `event_type="REPLY_LOCALE_RESOLVED"`，内部流类型 `stream_type="run.reply_locale"`，载荷 `payload_json={"reply_locale":"en-US"}`。这条记录同时支持 Runtime 恢复读取和 Gateway 订阅，不再单独写转发事件。`_tail_events` 和 `_persisted_submission_events` 都会跳过空的 `stream_type`。记录归属现有租户、会话、Run 和提交，不进入对话历史、模型上下文或公开事件，不回写共享快照。

使用 `application/run_events.py` 的 `EventWriter.append` 和由提交身份派生的稳定 `source_event_id`，沿用 `infrastructure/models/runtime.py` 的 `uq_canonical_event_source`。写入时按现有会话、Run 锁序校验执行权，竞争时读取同一提交已提交的结果。读取时校验记录类型与归属。回答追问时只用题目和候选识别业务作答，不读取提问提交的语言记录。读取语言决定必须匹配当前提交，禁止按 Run 或用户最近会话取值。

| 不变量 | 异常行为 | 验证 |
|---|---|---|
| 同一提交只有一个语言决定 | 重放复用原值，过期执行者退出 | B-02、并发测试 |
| 同一 Run 的不同提交分别裁决 | 续答按本次指令、用户记忆、原任务冻结值确定。新任务使用新快照 | B-01、B-02、G-04 |
| 已生成文字不能改变语言 | 仅按已有决定选择模板，保留正文和业务数据 | E-01、E-02 |
| 同一语言决定作用于每次提示和系统文案 | 按实际请求定位缺失或重复的提示，不在投递时修正文案 | S-01、S-02 |

### 3.5 接口与失败矩阵

内部接口分为确定语言、按提交读取语言两种操作。读者只得到规范化的 `en-US`、`zh-CN` 或未知值。共享内核接收结果，存储访问归 Runtime。公开 HTTP、WebChat 事件和 IM 出站命令沿用现有契约。

| 步骤 | 中断、失败或竞争 | 恢复方式与可见结果 | 验证 |
|---|---|---|---|
| 读取输入与启动记忆 | 旧快照缺字段或记忆读取降级 | 按三层顺序使用仍可信的来源，记录缺失项。禁止从上轮语言补值 | B-01、旧快照单测 |
| 保存语言 | 提交前中断，或执行权在等待期间变化 | 事务失败释放锁，按已有执行恢复机制重试。未提交的决定不能进入流。唯一键竞争读回已保存值。数据库故障不得当作语言缺失 | 数据库并发与故障测试 |
| Gateway 消费语言帧 | 旧流缺帧、字段缺失或值非法 | 只接受 `zh-CN`、`en-US`。无有效值时沿用入口语言，非法帧留诊断。已确认的值不被缺失或非法值覆盖 | G-01、G-02 |
| Gateway 恢复订阅 | 重连、重复帧、同一提交值冲突或非当前 Run | 同值幂等，异值告警并保留首次有效值，忽略其他 Run。按原游标续读，不重复发送或再次登记窗口 | G-03、G-04 |
| 登记企微窗口提示 | 入队失败或确认未知 | 保留 `reply_window_registration_failed` 等诊断。当前回复结束登记尝试，进度、正文与终态继续，不等待回执或重复登记。无绑定就没有到期提示，不能记为送达 | G-05、W-08 |
| 企微窗口到期 | 提示与终态竞争、失联、提示结果未知 | 沿用原发送资格校验。已终止则不追加提示。提示已关闭展示流时走原会话主动投递。结果未知按既有机制核实，禁止重发提示或提前另投终态 | G-05、W-04 至 W-09、B-03 |
| 已保存后继续调用模型 | 工具等待、重试、进程重启、用户续答 | 同一提交复用原值，用户续答按 §3.2 重新确定。沿用既有工具去重与取消语义 | S-01、S-02、B-02 |
| 生成失败与补充说明 | 调用前已停止，或已生成中文片段 | 已保存则只读该值。首次裁决前即停止时，按 §3.2 使用本次明确要求、已取得的用户记忆偏好和冻结默认值。原终止原因、记录和投递身份保留 | E-01、E-02、提前终止测试 |

### 3.6 性能、发布和回滚

- 首次有值时每次提交至多新增一条小型记录，内部流据此发出一帧。使用现有索引查找，运行中复用内存值。核对数据库访问次数、内部事件数与模型调用次数，正文增量无需查询语言。诊断只记录来源及关联身份。
- 复用现有事件表及索引，无需表结构迁移或历史回填。验证内部事件增加序号后，公开流游标、历史分页、压缩和重放仍正确。旧数据缺记录按上表处理。
- 先部署能识别 `run.reply_locale` 且可处理旧流的 Gateway，再发布 Runtime 写入方。回滚应用时保留内部记录，由旧版本按既有内部事件规则忽略。发布前验证旧版读取、重放及无重复投递。

## 4. 测试与验收

### 4.1 语言与正文分别取证

| 检查项 | 取证与判定 |
|---|---|
| 显式要求和追问答复 | 按 §3.2.1 每行的 ID 参数化执行，先断言提取值，再独立断言最终语言。选项原文和用户补充不得被改写。使用 `tests/agent_core/test_memory_language.py`、`tests/agent_runtime/test_human_input_parser.py` 和 `test_execution_defaults_settings.py`，覆盖 S-01、B-01、B-02。 |
| 模型请求 | 在 `tests/agent_core/test_prompt_builder.py` 与 `test_runner.py` 中记录实际发给测试模型的每次请求。同一提交的首轮、工具返回、等待恢复、压缩、重试均应有相同的有效语言约束，涵盖确认、进度、追问和结论。收到追问答复后，从新提交的首轮起核对新裁决结果。漏传、冲突或错传即不通过，最终回复恰好是英文也不能代替请求证据。 |
| 系统固定文案 | S-01、S-02 核对系统生成的进度、操作提示与收尾。E-01、E-02 用四种正文和提前终止条件，对照 `tests/agent_runtime/test_finalization_render.py`、`test_finalization_funnel.py`。固定模板语言错误即不通过。用户原文、业务名称、文件名和工具返回保留原值。 |
| 模型原话 | 对照 [人工场景](task-reply-language.scenarios.md) 单独记录确认语、旁白、问题正文和结论。请求约束正确、固定文案正确但仍出现异语时，语言裁决检查可通过，体验问题标为“仍可复现”。来源不清时保留现场待核实，不能据此宣称体验问题已解决。 |

### 4.2 内部流与恢复验证

| ID | 测试输入 | 可断言的结果 |
|---|---|---|
| G-01 | 入口中文，依次收到 `run.created`、有效值为 `en-US` 的 `run.reply_locale`、`model.started`、工具活动、断流 | 语言帧自身不增加可见消息。后续固定进度、窗口登记文案和断流提示为英文，原始正文与顺序不变。反向再测一次。 |
| G-02 | 入口英文，分别重放无语言帧、缺字段、空值、`fr-FR`、其他事件夹带 `reply_locale` 的流 | 均保留英文回退。已确定中文后重复上述输入则保持中文。已裁决后未调用模型，仍能按语言帧渲染固定说明。 |
| G-03 | 分别在语言帧之前、之后断开，按已处理序号续读。再注入重复帧、同提交冲突帧和其他 Run 的帧 | 前者补读，后者复用。已确定的语言不变，不重复写入、发送或绑定。冲突有诊断。 |
| G-04 | 任务冻结英文。首轮临时指定中文，追问时只答 `3`，分别使用无偏好账号和有中文偏好的账号。重放首轮并读取公开流及历史 | 续答分别为英文和中文。重放首轮仍为中文，不覆盖续答。内部流按原序号重放，公开流跳过语言帧且后续事件可达。历史与模型上下文没有该事件。 |
| G-05 | 分离 Run 受理、语言确定、登记入队、首次发送、确认和到期扫描 | 按 §4.3 的 W-01 至 W-09 逐项核对时序、文案及投递身份，并执行 B-03。 |

Gateway 使用 `tests/gateway/test_sse_parser.py`、`test_execution_progress.py`、`test_waiting_resume.py`、`test_progress_settings.py` 和 `test_capacity_webchat_gateway_sse.py`。Runtime 以隔离数据库验证并发幂等、回滚后无帧、重启后读取和公开投影。原六个场景分别在 IM 与 WebChat 执行，新增的 B-03 仅在企微执行。未覆盖的分支注明待验。

### 4.3 G-05 企微窗口时序与发布判定

固定测试数据使用入口中文、本次明确要求英文，再交换中英文复测。测试时将窗口设为 600 秒，提前量为 5 秒。以首次流式发送尝试为零点，目标调度点为第 595 秒，硬截止为第 600 秒。下表的时间均相对 T，单位为毫秒。调度点表示允许扫描的最早时间，不能用它代替企微的成功回执。

| 用例 | 输入和故障注入 | 必须观察到的结果 |
|---|---|---|
| W-01 | `run.created` 后排队 650 秒，期间多次强制刷新和定时刷新，再送达有效语言帧和模型开始事件 | 等待期间登记数、流式帧数均为 0，未写 T。先入队 1 条英文登记命令，后入队首条英文状态。首次发送才产生 T，D 与 H 距 T 分别为 595000 和 600000。 |
| W-02 | 分别让 Connector 先保存绑定、先确认首帧。重复登记、重复确认，并模拟断流重连 | 只完成任一项时无到期索引。两项齐备后原消息只有一个成员，分值为 D。绑定文案、原回调、T、D、H 均不变。 |
| W-03 | 首次尝试无确认，直到第 2000 毫秒才有后续帧获确认。另测全程无确认 | 前者以首次尝试的 T 计算 D，不能顺延 2000 毫秒。后者没有提示资格。 |
| W-04 | 已绑定且已确认，分别在 594999、595000、599999、600000 扫描，每个时间点使用独立回复 | 前者未到期。中间两组在其余条件成立时可领取一次发送资格，剩余预算分别为 5000、1 毫秒。最后一组禁止发送。获得资格与收到成功回执分别断言。 |
| W-05 | 让绑定或确认迟至 596000 才完成，再模拟双方齐备时已到 600000 | 前者仍以 595000 为索引分值，下一次扫描若仍在窗口内则按剩余预算尝试。后者不发提示。 |
| W-06 | 到点时分别模拟运行中、等待工具、排队、等待用户、已取消、已完成、状态查询失败、租约换主 | 仅前两组在未请求取消、原流有效时发送一次。重复扫描无第二条提示，已展示正文逐字保留。终态已先完成时不追加提示。 |
| W-07 | 缺帧及非法语言分别触发 §3.3.2 的旧流边界。另测直接终止、无窗口渠道及入口拒绝 | 每种旧流在首个活动前按入口语言登记一次，正文不被拦截。直接终止、拒绝和无窗口渠道均不登记，原交付照常完成。 |
| W-08 | 登记入队抛错、原回调失效、到期提示发送结果未知，分别执行 | 登记失败可观察，后续执行与终态不阻塞。回调失效不借用其他消息。提示结果未知不重复发，按原窗口和核实规则处理最终结果。 |
| W-09 | 在语言帧前后断线并恢复，重放同一提交。原任务默认中文且无用户偏好，首轮临时指定英文，收到追问后只答 `3` | 同一回复只登记一次，跨进程重放不覆盖首次绑定。续答按自己的消息以中文登记。已关闭的原气泡不再接收新进度，最终结果仅交付一次。 |

**验证依据**　Gateway 在 `tests/gateway/test_progress_settings.py`、`test_execution_progress.py` 和 `test_waiting_resume.py` 记录入队顺序、次数、文本与原消息身份。Connector 沿用 `tests/acceptance/im_gateway/test_connector_primitives.py` 的隔离 Redis 和录制渠道，覆盖先绑定与先确认两种顺序。边界计算使用可控时钟，真实 Redis 分别核对首次时间、索引分值和保留期限，避免依赖真实网络在 1 毫秒内返回。[自动化核验记录](task-reply-language.md) 列出各时间点的验证结果。真实企微回执与客户端体验仍按 B-03 验收。

**发布条件**　开发负责人提交 W-01 至 W-09 的自动化结果和脱敏时间记录，测试负责人提交 [B-03 真实企微验收](task-reply-language.scenarios.md#b-03-企微窗口提示与最终结果) 的录屏及原会话交付记录。漏发符合条件的提示、提前开窗、错误语言、截止后发送、重复展示、终态错投或缺少证据均不能判定通过。

## 5. 评审重点与未知项

1. **显式指令边界**。产品与测试负责人复核 §3.2.1，特别是作为选项的语言指令、否定与冲突。表外歧义默认不切换，非阻塞。
2. **企微首条进度的等待时间**。只在窗口渠道推迟首条临时进度，保留运行期限与原投递协议。Gateway 负责人记录从提交到首次可见进度的耗时，测试负责人按 §4.3 验证，缺证据时暂缓发布。
3. **模型遵循度**。统一输入约束不能保证每次生成都遵循指令。原截图首段中文的生成原因未知，Runtime 负责人用脱敏的同轮请求与原始输出核实。现场记录缺失不阻塞语言裁决修复。

## 6. Spec Compliance Matrix

| Spec / Rule | 落点及验证 |
|---|---|
| `i18n/harness-i18n#RULE-i18n-001` | §3.2 语言优先级，§3.3 本地化提示。B-01、E-01 |
| `snapshot/harness-snapshot#RULE-snapshot-001` | §3.4 共享快照不可变，执行权保护。B-02 |
| `snapshot/harness-snapshot#RULE-001` | §3.3 共享内核只接收中立输入。Runner 测试 |
| `snapshot/harness-snapshot#RULE-002` | §3.2 新旧快照与默认值。B-02、旧行单测 |
| `api/harness-api#RULE-api-002` | §3.4 持久化序号与按提交重放。G-03、G-04、数据库并发测试 |
| `im/harness-im#RULE-012` | §3.3.1 内部语言帧与固定文案。S-01、S-02、G-01 至 G-04 |
| `im/harness-im#RULE-020` | §3.2.1 自由文本仍能作答。S-01、B-01 |
| `im/harness-im#RULE-015` | §3.5 区分提示回执与终态送达。W-06、W-08 |
| `im/harness-im#RULE-016` | §3.3.2 题干和终态不因窗口登记重复发送。W-07、W-09 |
| `im/harness-im#RULE-022` | §3.3.2 原回调失效不借用其他消息。W-08 |
| `im/harness-im#RULE-023` | §3.3.2 首次尝试起算、绑定与确认、独立到期调度。§4.3、B-03 |
| `arch/harness-arch#RULE-003` | §3.5 终止时依据已知事实收尾。E-01 |
| `arch/harness-arch#RULE-005` | §3.5 正常完成与失败处理分开。E-02 |
| `arch/harness-arch#RULE-011` | §3.3 停止原因和阻塞事实分别呈现。E-01 |
| `test/harness-test#RULE-test-001` | §4 自动化与真实环境验收。全部场景 |
