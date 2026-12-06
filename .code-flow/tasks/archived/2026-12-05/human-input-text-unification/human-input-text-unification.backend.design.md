# 人工确认文本化与三端统一 · 后端设计

> v0.2 · 2026-12-05 · 设计评审中

> 口径：人工确认节点统一为普通文本问答。题干/预览写成 `ASSISTANT_MESSAGE` 并以通用 `message.completed` 公共事件投递；ask_user 宽松解析；记忆确认保留精确动词；Draft 用「确认」触发受门禁的确认工具；删除 Run 确认卡与 Draft 卡的全部公共协议。

## 1. 目标与边界

### 1.1 目标

- 一个 Run 内的人工提问（`ask_user` / 记忆确认）与一个 Draft 预览，都表现为会话里的一条普通 assistant 消息。
- WebChat / MSSWWEB 通过 SSE 直接拿到这条完成消息；企微由持久投递泵推送同一份文本。
- 用户回答就是普通用户消息：编号、选项内容、自己的答案或 `确认/拒绝`。
- 删除卡片协议：`confirmation.required`、`/resume`、`active_run.confirmation`、`CARD_REQUIRED`、`ConfirmationCard`、`DraftCard` 不再存在。
- BFF 只处理普通消息、`run.stage` 和普通发消息接口。

### 1.2 非目标

- 任务中心 `WAITING_HUMAN` 的列表/详情 UI、管理面确认弹窗、非聊天卡片。
- 定时任务 Draft 的生成、校验、执行逻辑与 Worker 表结构。
- 记忆写入模型、Run 中断模型、受理幂等模型。
- 旧卡片数据兼容；开发库旧等待数据清理或等待过期。

## 2. 关键决策

| ID | 决策 | 被否决项 | 理由 |
|----|------|---------|------|
| D-01 | 题干/预览落 `ASSISTANT_MESSAGE`，`stream_type="message.completed"` | 只写历史、前端拉历史；`message.delta`；`message.snapshot` | 完成消息需要独立原语；delta 会与回答合并，snapshot 会混淆重试分代 |
| D-02 | 新增公开 `message.completed` 事件，payload 与历史消息同形 | 复用 `confirmation.required`；新增 ask_user 专有事件 | 通用消息事件，BFF 不需要理解选项/卡片 |
| D-03 | ask_user 宽松解析：任何非空文本（含“先去开会、等会儿再选”这类暂缓/拒绝现在作答）都消费中断，best-effort 记录选择；选项只是建议，`allow_custom` 不再作为拒绝门 | 保留严格选项校验或保留 `allow_custom=false` 时才接受文本 | 模型结合题干理解自然回答；暂缓意图按回答消费，问题关闭并简短确认，不重复追问；`/stop` 只作显式取消 |
| D-04 | 记忆确认保留 `确认/拒绝/确认 <id>` 精确动词 | 模型推断同意 | RULE-memory-001 安全门 |
| D-05 | Draft 预览普通消息；新 Run 中用户回复 `确认`/`拒绝` 时，分别启用受门禁的 `confirm_schedule_draft`/`reject_schedule_draft` 工具；工具只处理**上一轮已展示**的最近 Draft | `/confirm <draft_id>`；新增确认端点；模型自确认 | 复用现有 Run/SSE/BFF；服务端按当前用户消息与预览所属 Run 门禁，模型不能绕过；拒绝立即生效 |
| D-06 | 删除卡片协议与 `/resume` | 保留兼容层 | 开发阶段一次性 breaking change；避免双协议 |
| D-07 | 三端投递：Web SSE；企微持久泵；题干事件不带 `stream_type` 以外的重复投递路径 | 由 StreamRenderer 发送题干 | 企微问题正文唯一发送者是 `message_delivery` |

## 3. 总体流程

### 3.1 ask_user

```mermaid
sequenceDiagram
    participant M as 模型
    participant R as Runtime
    participant DB as canonical_event
    participant W as Web/BFF
    participant I as 企微
    M->>R: ask_user(question, options?)
    R->>DB: RunInterrupt WAITING + ASSISTANT_MESSAGE(message.completed)
    R->>DB: run.stage WAITING_INPUT + ChannelNotification
    R-->>W: SSE message.completed + run.stage
    R-->>I: message_delivery 推送题干
    W->>R: 普通消息（编号/内容/自定义）
    R->>DB: USER_MESSAGE + HUMAN_INPUT_RESOLVED(ANSWERED)
    R->>M: resume，history 含题干与回答
```

- 题干正文使用现有 `_question_with_options` 渲染（题目 + 编号选项 + 回复提示 + `/stop`）；提示写“回复编号或选项内容，也可以直接说你的答案”。
- `RunInterrupt.options_json/proposal_json` 保留候选顺序、`multi_select` 与原始问题；`ask_user` 工具取消 `allow_custom` 参数与“只能选其一”的说明，选项只是建议。
- 回答解析：先尝试 `parse_human_input`；失败则回退为 `ParsedHumanInput(custom=(text,), free_text=True)`，不消费失败。
- `HUMAN_INPUT_RESOLVED` 记录 `input_text`、best-effort `selections`、`custom`；模型 note 明确要求“结合题干解释这条回答”。宽松回退的 `free_text=true` 必须把题目与原始输入一起放进 note，并走“按题干解释”的分支，不得复用精确自定义文本的“exactly this custom text”分支（否则“按第一个来”会被当成与选项无关的字面量）。
- **暂缓即回答**：用户说“先去开会、等会儿再选/先不选”时，该文本仍消费中断、关闭问题；模型只做简短确认并结束本轮，不重复问题、不要求 `/stop`。用户稍后补答是一条普通新消息，模型按历史里的题干继续。
- Gateway 不再为 ask_user 的非法选项发“我还在等你回答”纠错；该纠错分支随旧事件删除（记忆确认无效动词仍走显式提示）。
- `/stop` 走现有取消/关闭路径；过期/已关闭仍显式返回。

### 3.2 记忆确认

```mermaid
sequenceDiagram
    participant M as 模型
    participant R as Runtime
    participant DB as canonical_event
    participant W as Web/BFF
    M->>R: remember 候选
    R->>DB: RunInterrupt MEMORY_CONFIRMATION
    R->>DB: ASSISTANT_MESSAGE(text_prompt, message.completed)
    R->>DB: MEMORY_CONFIRMATION_REQUIRED(stream_type=NULL, 内部证据)
    R->>DB: run.stage WAITING_INPUT + 通知（指向题干消息）
    R-->>W: SSE 题干 + run.stage
    W->>R: 普通消息「确认」/「拒绝」
    R->>DB: MEMORY_CONFIRMATION_RESOLVED + 记忆写入
    R->>M: resume
```

- `MEMORY_CONFIRMATION_REQUIRED` 保留：`validated_proposal()` 用它核对 `prompt`、`proposal_hash`、`source_event_id`。
- 该行 `stream_type=NULL`，不再是公开事件；`confirmation_view`/`WebchatConfirmation` 删除。
- `prepare_confirmation` 保持严格动词，不再需要 `ConfirmationBinding`（原卡片身份）。
- 通知指向题干 `ASSISTANT_MESSAGE` 的事件 id，`_enqueue_run_push` 从 `text` 取正文。

### 3.3 定时任务 Draft

```mermaid
sequenceDiagram
    participant M as 模型
    participant R as Runtime
    participant DB as canonical_event
    participant K as Worker Draft API
    participant W as Web/BFF
    M->>R: draft_schedule(...)
    R->>K: 创建 Draft
    R->>DB: ASSISTANT_MESSAGE(message.completed, 内部 draft_id)
    R-->>W: SSE 预览 + run.stage
    Note over M,R: 本轮结束；Draft 保持 PENDING
    W->>R: 新 Run，用户消息「确认」或「拒绝」
    R->>M: history 含预览；按意图启用 confirm/reject 工具
    M->>R: confirm_schedule_draft() 或 reject_schedule_draft()
    R->>DB: 取会话最近一条带 draft_id、且属于上一轮 Run 的预览
    R->>K: 读取 + 确认/拒绝 Draft（消息 id 幂等）
    R->>M: 工具结果（已创建/已拒绝/失效/过期）
    Note over M,R: 拒绝后再收到「确认」：无待确认 Draft，模型按上下文重新生成预览，下一轮再确认
```

- 预览正文由 Runtime 从 Draft 卡片 DTO 渲染（做什么/何时/首次触发/结果去哪看/依赖/预算/UPDATE 差异），不再由 `DraftCard` 渲染。
- 预览消息的 canonical payload 额外带 `draft_id`、`draft_hash`、`expires_at`；历史投影只暴露 `text`，公开 `message.completed` 不带 draft 元数据。
- 当前 Run 的 `input_text` 是确认词时只启用 `confirm_schedule_draft`；是拒绝词时只启用 `reject_schedule_draft`。工具不接受模型自报 draft id。
- 工具只处理**上一轮 Run 已展示**的预览：预览事件的 `run_id` 必须不同于当前 Run。轮次之间可以隔着一次记忆确认（S-12），因此不设“上一条用户消息”下界；出站渠道要求最新预览在受信入口收到该用户消息前已确认送达同一目标。若另一条预览的发送与其重叠、晚到或结果未明，无法证明用户最后看到的是最新预览。Runtime 直接给出原会话重建预览的提示，不调用模型或 Worker。
- 工具取**会话内最近一条**带 `draft_id` 的预览消息；不向更早的 Draft 回退。多个 Draft 时“最近一条”是唯一可操作对象，旧 Draft 到期作废。
- Gateway 等待 Connector 回执超时只说明送达结果未知，命令仍可能迟到。Runtime 保留该投递待核实；发生在用户回复前、送达结果仍未知的同目标预览会阻止确认或拒绝，即使它更早超时。重建后仍无法确认时提示联系管理员检查投递。
- 工具先 `GET /internal/schedule-drafts/{id}` 核验 owner/agent/status/expiry，再 `POST .../confirm` 或 `POST .../reject`；`confirmation_surface=入站通道`、`ref=当前用户消息 id`，重放幂等。
- **拒绝立即失效**：`reject` 把 Draft 置为 `REJECTED`，之后“确认”不会命中它；旧 Draft 不再可操作。
- 拒绝后用户再回复“确认”：没有待确认 Draft，模型按对话上下文重新生成 Draft 并展示新预览；新预览属于当前 Run，不能在同一轮被确认，用户需在下一轮再次回复“确认”。
- 无待确认 Draft、已确认、已拒绝、已过期、无权限：工具返回显式结果，模型向用户说明；不创建定时任务。
- **结果可见性**：确认/拒绝工具返回结构化回执；模型应据此给出最终回复。若模型最终正文为空，Runtime 追加一条 `ASSISTANT_MESSAGE`（`message.completed`）回执，确保刷新后仍能看到创建/拒绝/失效结果。

## 4. 接口与契约

### 4.1 新增公开 SSE 事件

`WebchatCompletedMessageEvent`：

```json
{
  "type": "message.completed",
  "event_id": "derived-public-uuid",
  "seq": 123,
  "run_id": "uuid",
  "timestamp": "2026-12-05T00:00:00Z",
  "data": {
    "event_id": "derived-public-uuid",
    "seq": 123,
    "run_id": "uuid",
    "role": "ASSISTANT",
    "text": "请选择要发布的版本：\n1. ...\n2. ...\n\n回复编号或选项内容；也可以直接说你的答案。",
    "attachments": [],
    "created_at": "2026-12-05T00:00:00Z"
  }
}
```

- `data` 与历史 `WebchatHistoryMessage` 同形；历史消息的 `event_id` 是 canonical id，SSE 的 `event_id` 是公开派生 id，客户端以 `(run_id, seq)` 去重。
- 公开 SSE 投影唯一入口是网关 `webchat_streams.py`；Runtime 的 `public_events.py` 继续负责历史投影（`ASSISTANT_MESSAGE` 已经是普通历史消息）。
- 只允许 `role=ASSISTANT`、无 `draft`/`draft_status` 字段。
- 该事件进入 `PublicWebchatEvent` 判别联合，`parse_public_event` 支持。
- Gateway 的 `sse.KNOWN_EVENT_TYPES` 必须先登记 `message.completed`：解析器对未知事件显式记录后丢弃，漏登记会让事件在投影前就消失。

### 4.2 删除的公共契约

| 契约 | 处理 |
|------|------|
| `WebchatConfirmation` / `WebchatConfirmationOption` | 删除 |
| `WebchatConfirmationEvent` / `confirmation.required` | 删除 |
| `WebchatResumeRequest` / `/v1/runs/{id}/resume` | 删除（Runtime + Gateway + Console） |
| `WebchatActiveRun.confirmation` | 删除 |
| `WebchatScheduleDraftReady` / `schedule.draft.ready` | 删除；预览改为 `message.completed` |
| `WebchatHistoryMessage.draft` / `draft_status` | 删除 |
| `CARD_REQUIRED` | 删除 |
| `StructuredHumanAnswer` / `parse_structured_answer` | 删除 |

### 4.3 Runtime ↔ Worker

Draft 确认新增 Runtime 客户端方法：

| 方法 | Worker 接口 | 用途 |
|------|-------------|------|
| `get_schedule_draft(tenant, user, agent, draft_id)` | `GET /internal/schedule-drafts/{id}` | 确认前读 owner/status/expiry |
| `confirm_schedule_draft(tenant, user, draft_id, body, surface, ref)` | `POST /internal/schedule-drafts/{id}/confirm` | 用户确认生效；`ref` 作幂等来源 |
| `reject_schedule_draft(tenant, user, draft_id, surface, ref)` | `POST /internal/schedule-drafts/{id}/reject` | 用户拒绝；立即置 `REJECTED`，`ref` 作幂等来源 |

请求头沿用现有内部服务身份、租户、actor、agent、入口通道；确认体沿用 Worker 契约的 `confirmation_surface` / `confirmation_ref`。

Worker 新增拒绝入口 `POST /internal/schedule-drafts/{draft_id}/reject`：按 owner/agent 核属，仅允许 `PENDING` 且未过期的 Draft，置 `REJECTED`；同一 `confirmation_ref` 重放首次结果。拒绝不创建/修改 Schedule，也不消耗确认机会。

### 4.4 删除的 Runtime/Gateway 路由

- Runtime：`POST /v1/runs/{run_id}/resume`。
- Gateway：`POST /api/v1/webchat/runs/{run_id}/resume` 及 `runtime_client.resume_run` / `webchat_service.resume_run`。
- 普通 `POST /v1/runs` 继续承担“等待中输入答案”的 resume 语义。

## 5. 数据与事件

- 无表结构迁移。
- `canonical_event.stream_type` 新值：`message.completed`。
- 题干/预览：`event_type=ASSISTANT_MESSAGE`，`stream_type=message.completed`；历史与 SSE 同一条行。
- 记忆内部证据：`event_type=MEMORY_CONFIRMATION_REQUIRED`，`stream_type=NULL`。
- Draft 预览：`ASSISTANT_MESSAGE` payload 增加内部键 `draft_id` / `draft_hash` / `expires_at`；公开投影只取 `text`。
- `RunInterrupt` 不变。
- 不再写 `INTERRUPT_REQUIRED` / `schedule.draft.ready`。
- `run_submission` 不再写 `resume-run` endpoint；旧行不影响新链路。
- 旧卡片数据不迁移；开发库清库或等待过期。

## 6. 状态、错误与幂等

### 6.1 等待与回答

| 场景 | 行为 |
|------|------|
| `WAITING_INPUT` + 有效 HUMAN_INPUT + 普通文本 | 宽松解析并消费；写 `HUMAN_INPUT_RESOLVED`；Run 回到 CREATED |
| `WAITING_INPUT` + 有效 MEMORY_CONFIRMATION + `确认/拒绝` | 严格动词消费；写记忆与 `MEMORY_CONFIRMATION_RESOLVED` |
| 文本不是记忆动词 | `MEMORY_CONFIRMATION_INVALID`，中断保持 WAITING |
| 中断过期/已关闭 | `HUMAN_INPUT_CLOSED` / `MEMORY_CONFIRMATION_EXPIRED`，不消费 |
| 答题带附件 | 仍拒绝（现有规则） |
| 用户明确暂缓/稍后再答 | 作为回答消费并关闭问题；模型简短确认后结束本轮，不重复追问、不要求 `/stop` |
| `/stop` | 现有取消/关闭路径 |

宽松解析的模型 note：

```text
[Human input result: ANSWERED; question="..."; input="..."; selected=...?; 
interpret the user's answer against the question and options; 
if it does not match any option, treat it as the user's own answer; 
if the user defers or declines to answer now (e.g. "later", "going to a meeting"), 
acknowledge briefly and end this turn: the question is closed; 
do not repeat it and do not tell the user to send /stop; 
do not ask the same question again]
```

### 6.2 Draft 确认

| 场景 | 行为 |
|------|------|
| 用户消息是确认词，无活跃 Run，最近预览属于上一轮 Run、PENDING 且已送达当前渠道 | 工具确认；Worker 返回创建/更新回执 |
| 用户消息是拒绝词，无活跃 Run，最近预览属于上一轮 Run、PENDING 且已送达当前渠道 | 工具拒绝；Worker 置 `REJECTED`，立即失效 |
| 出站渠道最近预览在消息入站前无成功回执，或送达顺序不能确定 | Runtime 提示在同一会话重新生成预览并在看到后回复；不执行确认/拒绝 |
| 最近预览已 CONFIRMED/REJECTED/EXPIRED | 工具返回显式结果；不回退到更早 Draft |
| 拒绝后用户再回复“确认” | 无待确认 Draft；模型按上下文重新生成预览，下一轮再确认 |
| 当前 Run 内刚创建的预览 | 工具拒绝（预览 `run_id` 与当前 Run 相同），禁止自确认 |
| 用户消息不是确认/拒绝词 | 工具不可用；模型按普通对话处理 |
| 多个 Draft | 只认最近一条预览；旧 Draft 到期作废 |
| 同一条消息重投 | Worker 以 `confirmation_ref` + 幂等键重放首次结果 |
| 记忆确认同时等待 | 该消息先回答活跃 Run（`WAITING_INPUT`），不会进入 Draft 工具 |

### 6.3 可观测性

- 题干投递失败、Draft 预览发布失败、确认失败、待确认缺失：warning + 现有投递/任务指标。
- 宽松解析回退：不告警（正常路径），但记录的 `selections` 为空/部分时必须如实写 `input_text` 与 `free_text`。
- 旧事件类型被读到时按内部/未知过滤，不报错。

## 7. 代码落点

### 7.1 agent-runtime

| 文件 | 改动 |
|------|------|
| `application/human_question.py` | 题干写 `ASSISTANT_MESSAGE` + `message.completed`；删除 `WebchatConfirmation`；`ask_user` 工具取消 `allow_custom`、选项改为建议式描述 |
| `application/checkpoint.py` | 记忆题干写 `ASSISTANT_MESSAGE`；内部证据行 `stream_type=NULL`；通知指向题干 |
| `application/run_service.py` | 删除 `CARD_REQUIRED`；删除结构化/`ConfirmationBinding`；宽松解析；删除 `/resume` 方法；Draft 工具上下文 |
| `application/run_resume.py` | `resolve_generic_interrupts` 宽松回退；删除结构化答案 |
| `application/memory_confirmation_resume.py` | 删除 `confirmation_view`/`confirmation_selection`/binding；保留 `prepare_confirmation`/`consume_confirmation` |
| `application/task_tools.py` | Draft 预览普通消息；新增 `confirm_schedule_draft`/`reject_schedule_draft` 工具与门禁（当前消息意图 + 预览属于上一轮 Run）；删除卡片发布 |
| `application/schedule_draft_events.py` | 改为写 `ASSISTANT_MESSAGE` 预览（或合并进 task_tools） |
| `application/task_client.py` | 新增 Draft 读取/确认/拒绝方法 |
| `application/public_events.py` | 删除 confirmation/draft 投影；历史继续保持 `ASSISTANT_MESSAGE` 普通消息（公开 SSE 由网关投影） |
| `application/webchat_history.py` | 删除 `_confirmation_view`/`_generic_option_confirmation`；删除 draft 投影 |
| `application/executor.py` | `TaskSubmissionContext` 增加 `input_text` / `input_message_id` / `confirmation_intent` / `rejection_intent` |
| `application/run_submission.py` | 移除 `ENDPOINT_RESUME_RUN` 使用（或保留常量不再写入） |

### 7.2 agent-worker

| 文件 | 改动 |
|------|------|
| `api/schedule_drafts.py` | 新增 `POST /{draft_id}/reject`；内部服务身份、actor/agent 头、幂等键 |
| `application/schedule_drafts.py`（或 `schedule_confirm.py`） | 拒绝服务：核属、`PENDING`、未过期、置 `REJECTED`、幂等回执 |
| 测试 | 拒绝立即失效；已确认/已过期不可拒绝；重投幂等；拒绝后确认被拒 |

### 7.3 im-gateway

| 文件 | 改动 |
|------|------|
| `application/webchat_streams.py` | `message.completed` 投影；删除 confirmation/draft 映射 |
| `application/sse.py` | 已知事件集合增/删 |
| `application/stream_renderer.py` | 删除 `interrupt.required` / `memory.confirmation_required` 分支；不处理 `message.completed` |
| `application/progress.py` | 删除旧问题事件的 WAITING_INPUT 映射；由 `run.stage` 覆盖 |
| `application/inbound.py` | 删除 `/confirm <id>` 命令分支（Draft 走普通消息 + 工具）；保留 `HUMAN_INPUT_INVALID` 纠错分支（宽松解析后只在结构性冲突时可达），文案随新口径更新；`awaiting_input` 由 `run.stage` |
| `application/inbound_schedules.py` / `main.py` | 删除 `ChatScheduleService` 与 `/confirm` 装配（Draft 确认改走 Runtime 工具 → Worker 内部接口） |
| `application/runtime_client.py` / `webchat_service.py` / `api/webchat.py` | 删除 resume |
| `metrics.py` | 删除 `confirmation.required` 可选事件词条 |

### 7.4 contracts

- `webchat_events.py`：新增 `WebchatCompletedMessageEvent`，加入 union/parser；删除 `WebchatConfirmationEvent` / `WebchatScheduleDraftReadyEvent`。
- `webchat.py`：删除 `WebchatConfirmation*`、`WebchatResumeRequest`、`WebchatScheduleDraftReady`、`WebchatActiveRun.confirmation`、历史消息 `draft`/`draft_status`。
- `scheduling.py`：删除 `SCHEDULE_CONFIRM_COMMAND` 与 `/confirm` 对外协议；Console 任务中心的 Draft 确认仍走独立内部接口，不受影响。

## 8. 测试设计

### 8.1 契约/集成

- `message.completed` 解析/投影；与历史消息同形；`(run_id, seq)` 去重。
- 不再存在 `confirmation.required` / `schedule.draft.ready` 公开事件。
- `active_run` 不再返回 `confirmation`；`/resume` 返回 404/未注册。

### 8.2 Runtime

- ask_user：题干 `ASSISTANT_MESSAGE` + `message.completed`；等待时普通文本消费；编号/标签/自定义/自然语言；暂缓回答关闭问题且不追问；`/stop`；过期/关闭。
- 记忆：题干普通消息；`确认/拒绝` 消费；内部证据行 `stream_type=NULL`；`validated_proposal` 仍通过；无效动词保持 WAITING。
- Draft：预览普通消息带内部 `draft_id`；`确认` 新 Run 启用工具并确认；`拒绝` 立即置 `REJECTED`；非确认/拒绝词工具不可用；同轮新建预览不可确认；拒绝后“确认”重新生成预览；最近预览过期/已确认/已拒绝不回退；消息 id 幂等。
- Worker：拒绝路由的 owner/agent/status/expiry 校验；拒绝后确认返回显式失效；重投幂等。
- 受理：无 `CARD_REQUIRED`；等待中答题身份仍绑定同一 Run/中断；并发/重投不变。

### 8.3 Gateway

- `message.completed` 投影；无题干重复推送（企微 pump 唯一发送）。
- `run.stage=WAITING_INPUT` 设置 `awaiting_input` 与进度停止；删除旧事件分支后仍成立。
- 删除 resume 路由后普通消息仍能 resume。

### 8.4 前端

见前端设计：完成消息追加/去重、气泡边界、等待输入可发送、删除卡片。

## 9. 风险与依赖

| 风险 | 影响 | 应对 |
|------|------|------|
| `message.completed` 与历史重复 | 两条题干 | 用 `(run_id, seq)` 去重；契约/前端测试覆盖刷新与重连 |
| 宽松答案被无意消费 | 用户想聊天却答了题 | 题干提示；`/stop`；模型可再问 |
| Draft 工具未被模型调用 | 用户回复确认但未创建 | 工具描述 + 预览提示；工具结果显式；验收覆盖 |
| 最近 Draft 过期/已确认 | 用户确认失败 | 显式说明，不回退到更早 Draft |
| 删除 `/resume` 等 API | 旧 BFF 不可用 | 外部 BFF 同步；开发阶段接受 |
| 企微题干重复 | 收到两遍 | 题干事件不进入 StreamRenderer；pump 唯一发送 |
| 进度计时仍依赖旧事件 | 企微计时异常 | 删除旧映射后用 `run.stage` 回归 |

## 10. 需求追溯

| 用户故事 | 功能 | 设计落点 | 场景 |
|---------|------|---------|------|
| US-01/02/03 | FEAT-01/02/06 | §3.1、§4.1 | S-01..S-06 |
| US-04 | FEAT-03 | §3.2 | S-07、S-08 |
| US-05/06 | FEAT-04 | §3.3、§7.2 | S-09..S-12、S-15 |
| US-07 | FEAT-01/07 | §4.1、§6 | S-13、E-05 |
| US-08 | FEAT-05 | §4.2/4.4 | S-14 |
| US-09 | FEAT-07 | §6 | E-01..E-06 |

## 11. Spec Compliance Matrix

| Spec/Rule | 设计影响 | 设计落点 | 验收场景 | 状态 |
|-----------|---------|---------|---------|------|
| `api/harness-api#RULE-api-002` | 回答/Draft 确认按消息 id 幂等 | §3.3、§6.2 | E-05、S-11 | applied |
| `im/harness-im#RULE-im-002` | 核心域无渠道分支；投递差异在适配器/网关 | §3、§7 | S-01..S-03 | applied |
| `im/harness-im#RULE-im-005` | 删除会话后确认/回答不可复活 | §6 | E-06 | applied |
| `im/harness-im#RULE-012` | 题干/确认/错误文案按 locale | §3.1..3.3 | S-01..S-12 | applied |
| `im/harness-im#RULE-014` | MSSWWEB 仍按 Web surface 接入 | §4 | S-03 | applied |
| `im/harness-im#RULE-015` | 题干推送与确认结果可对账 | §3、§6.3 | S-04、S-10 | applied |
| `memory/harness-memory#RULE-memory-001` | 记忆确认精确动词，模型不能推断 | §3.2、§6.1 | S-07、E-02 | applied |
| `memory/harness-memory#RULE-memory-002` | 记忆写入仍走原锁序/幂等 | §3.2 | S-07、E-02 | applied |
| `frontend/harness-frontend#RULE-front-001` | 完成消息/确认结果经服务层 | 前端设计 §3.5 | S-01、S-09 | applied |
| `frontend/harness-frontend#RULE-front-003` | 题干到达前的等待占位不回退 | §3、前端设计 §3.6 | S-01 | applied |
| `test/harness-test#RULE-test-001` | 关键流程用真实 PG/Redis/HTTP 集成覆盖 | §8 | 全部 | applied |

---

*文档结束*
