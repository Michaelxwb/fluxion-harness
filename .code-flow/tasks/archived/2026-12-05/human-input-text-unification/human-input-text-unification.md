---
{"version":1,"requirement":"human-input-text-unification"}
---
# Tasks: human-input-text-unification

<!--
一个需求一份任务文档。每个 TASK 使用一个 `## TASK-NNN: 标题` 段。
本计划基于 PRD v0.4、后端设计 v0.2、前端设计 v0.2、场景 v0.2。
所有 TASK 串行：后者以先落地的题干/预览事实为前提，避免同一批改动落在同一批文件上互相踩。
-->

## TASK-001: 公共完成消息事件（契约 + Runtime/Gateway 投影）

- **Status**: done
- **Depends**:
- **Source**: human-input-text-unification.backend.design.md#41-新增公开-sse-事件, human-input-text-unification.backend.design.md#5-数据与事件, human-input-text-unification.prd.md#FEAT-01
- **Scenarios**: S-10, S-13
- **Spec-Refs**: api/harness-api, im/harness-im, frontend/harness-frontend, test/harness-test
- **Paths**: packages/contracts/src/muad_contracts/webchat_events.py, packages/contracts/src/muad_contracts/webchat.py, apps/agent-runtime/src/muad_agent_runtime/application/public_events.py, apps/im-gateway/src/muad_im_gateway/application/webchat_streams.py, apps/im-gateway/src/muad_im_gateway/application/sse.py, tests/contracts/test_capacity_webchat_event_contracts.py, tests/gateway/test_capacity_webchat_gateway_sse.py, tests/agent_runtime/test_capacity_webchat_public_projection.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "completed-event-contract",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/contracts/test_capacity_webchat_event_contracts.py", "tests/gateway/test_capacity_webchat_gateway_sse.py", "tests/agent_runtime/test_capacity_webchat_public_projection.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

新增通用公开事件 `message.completed`：一条已完成的助手消息（题干、Draft 预览）除写历史外，还以该事件实时投递给 Web surface。

- 契约新增 `WebchatCompletedMessageEvent`：`data` 与历史消息 `WebchatHistoryMessage` 同形（`role=ASSISTANT`、`text`、`seq`、`run_id`、`attachments`、`created_at`），加入 `PublicWebchatEvent` 判别联合与 `parse_public_event`。
- Gateway 的 `sse.KNOWN_EVENT_TYPES` 先登记 `message.completed`（解析器对未知帧显式记录后丢弃，漏登记会在投影前丢事件），再在 `PUBLIC_STREAM_EVENT_TYPES` 增加 `message.completed → message.completed`；projector 由帧身份（`run_id`/`seq`/`timestamp`）与载荷 `text` 组装 history 同形 `data`；缺 `text`、非字符串或 `role != ASSISTANT` 时按坏载荷显式失败，不得静默丢帧。
- 去重身份是 `(run_id, seq)`；同一帧重放不产生第二条公开事件，公开 `event_id` 仍由 `(run_id, seq)` 派生。
- 该事件是通用消息事件：不携带选项、卡片、中断或 ask_user 专有字段；企微流渲染器不认识它，题干仍由持久投递泵唯一发送（本 TASK 不改 renderer）。
- Runtime 历史投影继续把 `ASSISTANT_MESSAGE` 当普通历史消息；`message.completed` 只作为 `stream_type` 标识，不新增历史白名单分支。

### Checklist

- [x] 契约 DTO、判别联合与 parser 支持 `message.completed`，shape 与历史消息一致
- [x] Gateway `KNOWN_EVENT_TYPES` 与公开白名单都登记该事件，projector 投影成功，坏载荷显式失败并留告警
- [x] 契约测试覆盖 payload 形状、`(run_id, seq)` 幂等与缺字段拒绝
- [x] Runtime 历史投影不把同一条 `ASSISTANT_MESSAGE` 重复成流事件
- [x] 声明测试通过

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "im/harness-im",
    "rule": "已完成助手消息以通用公共事件交付：题干/预览等已完成的 `ASSISTANT_MESSAGE` 通过 `message.completed` 事件投影给 Web surface，payload 与历史消息同形（`role=ASSISTANT`、`text`、`run_id`、`seq`、`attachments`、`created_at`），客户端按 `(run_id, seq)` 去重；不得为人工提问/确认新增专有事件类型，也不得用 `message.delta`/`message.snapshot` 承载完整题干。Push surface 的正文仍由持久投递泵按 canonical 事件唯一发送，流渲染器不因该事件重复发送。",
    "evidence": "后端设计 §4.1/§5，PRD FEAT-01/FEAT-06"
  }
]
```

### Log

- [2026-12-05] created
- [2026-12-05T13:12:13.601Z] started tests=00afce3b7ca5

### Verification

- 尚未执行
- 2026-12-05T13:15:43.373Z PASS commands=1/1 executed=1 deduped=0 elapsed=31094ms tests=00afce3b7ca5 head=1376adc5132f dirty=1
  - completed-event-contract PASS exit=0
## TASK-002: ask_user 题干文本化与宽松回答

- **Status**: done
- **Depends**: TASK-001
- **Source**: human-input-text-unification.backend.design.md#31-ask_user, human-input-text-unification.backend.design.md#61-等待与回答, human-input-text-unification.prd.md#FEAT-02
- **Scenarios**: S-01, S-02, S-14, S-16, E-01, B-01, B-02, B-03
- **Spec-Refs**: api/harness-api, im/harness-im, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/agent-runtime/src/muad_agent_runtime/application/human_input_parser.py, apps/agent-runtime/src/muad_agent_runtime/application/human_input_outcome.py, apps/agent-runtime/src/muad_agent_runtime/application/run_resume.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, config/api-messages.yaml, .code-flow/specs/im/harness-im.md, tests/gateway/test_human_input_error_render.py, tests/agent_runtime/test_human_input_parser.py, tests/agent_runtime/test_interrupt_checkpoint.py, tests/agent_runtime/test_human_input_resolution_context.py, tests/agent_runtime/test_run_service.py, tests/agent_runtime/test_runs_api.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "ask-user-text",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_human_input_parser.py", "tests/agent_runtime/test_interrupt_checkpoint.py", "tests/agent_runtime/test_human_input_resolution_context.py", "tests/agent_runtime/test_run_service.py", "tests/agent_runtime/test_runs_api.py"],
    "timeout": 420,
    "parallel": true
  }
]
```

### Description

`ask_user` 的题干成为普通助手消息，用户任何非空文本都作为答案交给模型解释；删除“网页必须走卡片 /resume”的受理分支。

- `HumanQuestion.suspend` 不再按 `run.deadline_at` 分叉：始终写 `ASSISTANT_MESSAGE` + `stream_type="message.completed"`，payload 只有 `text`（题干 + 编号选项 + 回复提示 + `/stop`），不再写 `INTERRUPT_REQUIRED`/`confirmation` DTO/`text_prompt`；`RunInterrupt.options_json/proposal_json` 继续保存候选与原始问题。
- `ask_user` 工具描述与 schema 取消 `allow_custom`：选项只是建议，不再有“只能选其一”的说明；`RunInterrupt` 仍保存候选顺序与 `multi_select`。
- 题干提示改为“回复编号或选项内容；也可以直接说你的答案；`答 <内容>` 表示自定义答案”；`config/api-messages.yaml` 的 `human_input_clarify_*` 按该口径更新，中英文同步。
- 回答解析：先按现有 `parse_human_input`（编号/选项内容/`答` 前缀）解析；解析按落库的 `allow_custom`（新会话恒为 False）；解析失败（非空、未过期、未关闭）时回退为 `ParsedHumanInput(custom=(text,), free_text=True)`，不返回 `HUMAN_INPUT_INVALID`。**不要为了让选项外文本直接通过而传 `allow_custom=True`**：解析器会把隐式自定义标成 `free_text=False`，note 随即写成“exactly this custom text”，自然回答就无法再按题干映射到选项。`_preflight_human_resume` 与 `resolve_generic_interrupts` 必须用同一宽松口径（只改一处会在预检阶段先失败）。空文本、已过期/已关闭仍显式拒绝。
- 模型 note 改为“结合题干与选项解释这条回答；匹配不上选项就当作自定义答案；歧义时再问，不要重复同一问题”；宽松回退的 `free_text=true` 必须带题目与 `input` 并走该分支，不得复用精确自定义文本的“exactly this custom text”分支。
- 暂缓即回答：用户说“先去开会、等会儿再选/先不选”时同样消费中断并关闭问题；note 要求模型简短确认后结束本轮，不重复题目、不要求 `/stop`。稍后补答按普通新消息结合历史继续。Gateway 的 ask_user 非法选项纠错（“我还在等你回答”）不再因普通文本触发；宽松解析后只剩结构性冲突可达，分支保留、文案随新口径更新。
- 删除 `_resume_active` 中网页等待输入 `CARD_REQUIRED` 的分支：网页等待输入时普通消息即为答案；保留“受理时 Run 已在等待且问题仍有效”与“问题在消息之后出现”的既有身份校验。
- `_resume_run`/`_preflight_human_resume` 停止要求 `StructuredHumanAnswer`/`ConfirmationBinding`（`/resume` 路由与 DTO 的删除留给 TASK-006）。
- 同步 `im/harness-im` Conventions 中“WAITING_INPUT 只走合法 resume”的表述为“普通消息即为答案并续接原 Run”。

### Checklist

- [x] 题干只有 `ASSISTANT_MESSAGE` + `message.completed` 一条写入路径，不再产生 `INTERRUPT_REQUIRED`
- [x] 编号/选项内容/`答 X`/自然语言（含多选）都被消费；空文本与过期/关闭仍显式失败
- [x] `CARD_REQUIRED` 分支删除，网页等待中输入普通消息能续接原 Run
- [x] 结构化答案/卡片绑定不再是续接前提，既有身份/幂等校验保留
- [x] `ask_user` 工具取消 `allow_custom` 严格门，选项只作建议
- [x] 暂缓/稍后再答被消费为回答：问题关闭、简短确认、不重复追问、不要求 `/stop`
- [x] 题干提示与 i18n 词条中英文同步
- [x] 声明测试通过

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "im/harness-im",
    "rule": "人工提问是普通对话：`ask_user` 的题干作为普通助手消息（`message.completed`）展示，选项只是建议，等待状态只由 `run.stage=WAITING_INPUT` 表达；用户回答走普通发消息接口，任何非空文本（含“先去开会、等会儿再选”这类暂缓作答）都作为答案交给模型结合题干解释，不得因“不是合法选项”拒绝。暂缓或拒绝现在作答时，模型简短确认并结束本轮，不重复追问、不要求用户发送 `/stop`；只有空文本、已过期/已关闭与记忆确认动词不合法才显式拒绝；客户端不得被要求解析确认卡或调用 Run resume 专有接口来答题。",
    "evidence": "后端设计 §3.1/§6.1，PRD FEAT-02，场景 S-01/S-02/B-01"
  }
]
```

### Log

- [2026-12-05] created
- [2026-12-05T13:15:59.550Z] started tests=b6768c2e5e41

### Verification

- 尚未执行
- 2026-12-05T13:21:04.627Z PASS commands=1/1 executed=1 deduped=0 elapsed=48811ms tests=b6768c2e5e41 head=9c689ba541fd dirty=1
  - ask-user-text PASS exit=0
## TASK-003: 记忆确认题干文本化

- **Status**: done
- **Depends**: TASK-002
- **Source**: human-input-text-unification.backend.design.md#32-记忆确认, human-input-text-unification.prd.md#FEAT-03
- **Scenarios**: S-03, S-05, S-06, S-12, E-02, E-05
- **Spec-Refs**: memory/harness-memory, im/harness-im, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_confirmation_resume.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_confirmation.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_notifications.py, apps/agent-runtime/src/muad_agent_runtime/application/webchat_history.py, .code-flow/specs/im/harness-im.md, tests/agent_runtime/test_memory_confirmation_stream_type.py, tests/agent_runtime/test_memory_redesign_confirmation.py, tests/agent_runtime/test_memory_redesign_resume.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "memory-confirmation-text",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_memory_confirmation_stream_type.py", "tests/agent_runtime/test_memory_redesign_confirmation.py", "tests/agent_runtime/test_memory_redesign_resume.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

记忆候选提示成为普通助手消息，用户仍只能用 `确认`/`拒绝`/`确认 <id>` 精确动词消费。

- `suspend_memory_confirmation` 在同一事务里写两条事实：`ASSISTANT_MESSAGE` + `message.completed`（正文 = 候选提示，含候选内容、`确认/拒绝` 方式、有效期）；`MEMORY_CONFIRMATION_REQUIRED` 保留为内部证据行，`stream_type=NULL`，不再投影公开事件、不再携带 `confirmation` 卡片 DTO。
- `RunInterrupt` 与 proposal 事实不变；`validated_proposal` 仍核对 `prompt`、`proposal_hash`、`source_event_id`。
- 通知指向题干 `ASSISTANT_MESSAGE` 的事件 id；投递文本取该事件正文，保证企微只收到一份题干。
- `prepare_confirmation` 保持精确动词；删除对 `ConfirmationBinding` 的依赖；无效动词仍返回 `MEMORY_CONFIRMATION_INVALID` 且中断保持 WAITING。
- `webchat_history` 删除记忆提示的 confirmation 投影；历史里只出现题干与 `MEMORY_CONFIRMATION_RESOLVED`。
- 同步 `im/harness-im` Conventions：记忆题干走 `message.completed`，由持久泵推送；`memory.confirmation_required` 只作内部证据，StreamRenderer/Progress 不再识别它。

### Checklist

- [x] 记忆题干以 `ASSISTANT_MESSAGE` + `message.completed` 写入，候选内容完整可见
- [x] `MEMORY_CONFIRMATION_REQUIRED` 仅内部行（`stream_type=NULL`），`validated_proposal` 仍通过
- [x] 通知/企微投递指向题干事件，正文只发送一次
- [x] 精确动词不变；无效动词、过期、已撤销显式失败且不保存记忆
- [x] `im/harness-im` 旧 convention 改写
- [x] 声明测试通过

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "memory/harness-memory",
    "rule": "记忆确认的展示与消费：候选提示以普通助手消息（`message.completed`）展示并进入历史，`MEMORY_CONFIRMATION_REQUIRED` 只作为内部证据行保留（不投影公开事件、不携带卡片 DTO）；只有真实用户文本 `确认`/`拒绝`/`确认 <id>` 能消费候选，无效或缺失动词不得保存记忆，也不得由模型从自然语言推断同意。",
    "evidence": "后端设计 §3.2，PRD FEAT-03/NFR-SEC-01，场景 S-05/S-06/E-02"
  }
]
```

### Log

- [2026-12-05] created
- [2026-12-05T13:40:33.011Z] started tests=caedf7ac9fb4

### Verification

- 尚未执行
- 2026-12-05T13:41:52.125Z PASS commands=1/1 executed=1 deduped=0 elapsed=77500ms tests=caedf7ac9fb4 head=b02e7dff0e69 dirty=1
  - memory-confirmation-text PASS exit=0
## TASK-004: Draft 预览文本化与受门禁确认/拒绝工具

- **Status**: done
- **Depends**: TASK-003
- **Source**: human-input-text-unification.backend.design.md#33-定时任务-draft, human-input-text-unification.backend.design.md#43-runtime--worker, human-input-text-unification.prd.md#FEAT-04
- **Scenarios**: S-03, S-07, S-08, S-09, S-11, S-12, S-15, E-03, E-04, E-05, E-07, E-08, E-09
- **Spec-Refs**: worker/harness-worker, api/harness-api, im/harness-im, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/draft_authorization.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py, apps/im-connector/src/muad_im_connector/channels/wecom/sdk_port.py, apps/im-connector/src/muad_im_connector/runtime.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/inbound_streams.py, packages/contracts/src/muad_contracts/channel.py, packages/contracts/src/muad_contracts/runtime.py, migrations/versions/0066_message_delivery_assistant_target_time.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py, apps/agent-runtime/src/muad_agent_runtime/application/task_client.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_submission.py, apps/agent-worker/src/muad_agent_worker/api/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/application/schedule_drafts.py, apps/agent-worker/src/muad_agent_worker/application/schedule_confirm.py, packages/contracts/src/muad_contracts/scheduling.py, tests/agent_runtime/test_draft_authorization.py, tests/gateway/test_scheduled_v2_wecom_flow.py, tests/im_connector/test_runtime_inbound.py, tests/agent_runtime/test_scheduled_v2_draft_events.py, tests/agent_runtime/test_scheduled_v2_intent_tools.py, tests/agent_runtime/test_scheduled_v2_runtime_adapter.py, tests/agent_runtime/test_run_empty_reply.py, tests/agent_worker/test_scheduled_v2_drafts.py, tests/agent_worker/test_scheduled_v2_confirm.py, tests/agent_runtime/test_runner_executor.py, tests/migrations/test_message_delivery_assistant_kind.py, apps/im-gateway/src/muad_im_gateway/api/delivery.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/gateway_delivery_client.py, packages/api-kit/src/muad_api/error_codes.py, tests/gateway/test_delivery_stream.py, tests/agent_runtime/test_gateway_delivery_client.py, config/api-messages.yaml
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "draft-text-confirm",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_draft_authorization.py", "tests/gateway/test_scheduled_v2_wecom_flow.py", "tests/im_connector/test_runtime_inbound.py", "tests/agent_runtime/test_scheduled_v2_draft_events.py", "tests/agent_runtime/test_scheduled_v2_intent_tools.py", "tests/agent_runtime/test_scheduled_v2_runtime_adapter.py", "tests/agent_runtime/test_run_empty_reply.py", "tests/agent_worker/test_scheduled_v2_drafts.py", "tests/agent_worker/test_scheduled_v2_confirm.py", "tests/agent_runtime/test_runner_executor.py", "tests/architecture/test_channel_neutrality.py", "tests/test_configuration_inventory.py", "tests/gateway/test_delivery_stream.py", "tests/agent_runtime/test_gateway_delivery_client.py"],
    "timeout": 420,
    "parallel": true
  },
  {
    "id": "draft-preview-migration",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/migrations/test_message_delivery_assistant_kind.py"],
    "timeout": 420,
    "parallel": true
  }
]
```

### Description

Draft 预览成为普通助手消息；用户回复 `确认`/`拒绝` 由后续 Run 的受门禁工具执行，不再要求 `/confirm <draft_id>`。

- 预览：Runtime 从 Draft DTO 渲染正文（做什么、何时、首次触发、结果去哪看、依赖、预算、UPDATE 差异）写 `ASSISTANT_MESSAGE` + `message.completed`；canonical payload 额外保存 `draft_id`/`draft_hash`/`expires_at`，公开投影只取 `text`；不再写 `schedule.draft.ready`，回执不再暴露 `confirm_command`。
- 工具：新增 `confirm_schedule_draft()` 与 `reject_schedule_draft()`，只在当前用户消息是确认词/拒绝词时分别启用；工具不接受模型自报 draft id。
- 门禁：取会话内最近一条带 `draft_id` 的预览消息，且预览事件的 `run_id` 必须不同于当前 Run（禁止同轮自确认）；不回退到更早 Draft。门禁不满足时工具不可用，按普通对话处理。
- 会话预览以原有索引反向定位。出站确认复用受信入口时间、投递回执与发送尝试；同一目标的竞争预览按送达时间和无回执状态分别查索引，只复核候选的发送尝试，不轮询。普通消息不查 Draft。
- 调用：`task_client` 新增 `get/confirm/reject_schedule_draft`；确认前读 owner/agent/status/expiry，再以当前用户消息 id 作 `confirmation_ref` 调 Worker，重放幂等。
- Worker 新增 `POST /internal/schedule-drafts/{draft_id}/reject`：按 owner/agent 核属，仅 `PENDING` 且未过期可拒绝，置 `REJECTED`；同一 `confirmation_ref` 重放首次结果；不创建/修改 Schedule。
- 拒绝立即失效；之后“确认”命中不到旧 Draft，模型按上下文重新生成预览（新预览属于当前 Run，需下一轮再确认）。
- 结果可见：工具返回结构化回执；若模型最终正文为空，Runtime 追加一条 `ASSISTANT_MESSAGE`（`message.completed`）回执，刷新后仍可见。
- `TaskSubmissionContext` 增加 `input_text`/`input_message_id`/`confirmation_intent`/`rejection_intent`；`SCHEDULE_CONFIRM_COMMAND` 不再由回执要求用户记忆（常量删除留给 TASK-006）。

### Checklist

- [x] 预览是普通消息，正文含关键信息，payload 带内部 `draft_id` 且公开投影只含 `text`
- [x] 确认/拒绝工具只在对应意图下启用，取最近一条“上一轮 Run”的预览，同轮预览不可确认
- [x] 确认/拒绝经 Worker 接口生效，`confirmation_ref` 幂等；拒绝立即置 `REJECTED`
- [x] 拒绝后再“确认”走重新生成预览路径，不确认旧 Draft、不直接创建
- [x] 最近预览已确认/已拒绝/已过期或无待确认时返回显式结果且不回退
- [x] 最终正文为空时补回执消息
- [x] 出站消息入站后才收到回执、或存在可能乱序的预览时，拒绝绑定并在原会话直接提示，不调用模型或 Worker
- [x] 声明测试通过

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "worker/harness-worker",
    "rule": "Draft 的确认/拒绝是用户动作，只能由真实用户消息的确认来源驱动（`confirmation_surface` + `ref=用户消息 id`），模型或同轮创建不能自确认；只处理会话内最近一条、且属于上一轮 Run 的已展示预览，不回退到更早 Draft。出站入口须能证明最新预览在用户动作到达前已送达同一目标，且其他预览没有歧义地抢占最后展示位置。✅ 回执早于动作、较早预览的送达早于最新预览的发送。❌ 用执行期间才写入的回执授权旧消息，把等待回执超时当成发送结束，或在乱序/顺序不明时回退。拒绝立即把 `PENDING` Draft 置 `REJECTED`，不创建/修改 Schedule；同一确认来源重放返回首次结果。拒绝后再“确认”时没有待确认 Draft，必须重新生成预览并再次请求确认。",
    "evidence": "后端设计 §3.3/§4.3/§6.2，PRD FEAT-04/NFR-IDEM-01，场景 S-09/S-15/E-03/E-07/E-08/E-09"
  }
]
```

### Log

- [2026-12-05] created
- [2026-12-05T13:50:39.338Z] started tests=cc1047ddf030
- [2026-12-05T18:03:32.618Z] reopen: Review follow-up: fence outbound Draft confirmation by ingress time and delivery order
- [2026-12-05T18:11:10.376Z] reopen: Verify and bound the competing preview lookup using the PostgreSQL route and receipt time index
- [2026-12-05T18:15:40.623Z] reopen: Do not use the Gateway timeout as an upper bound for an unresolved preview send

### Verification

- 尚未执行
- 2026-12-05T13:51:29.621Z PASS commands=1/1 executed=1 deduped=0 elapsed=48762ms tests=cc1047ddf030 head=a43255e5b7a1 dirty=1
  - draft-text-confirm PASS exit=0
- 2026-12-05T18:08:00.366Z PASS commands=1/1 executed=1 deduped=0 elapsed=59999ms tests=6335b23365c3 head=5458f4d44f41 dirty=1 tests-changed
  - draft-text-confirm PASS exit=0
- 2026-12-05T18:13:16.556Z FAIL commands=0/1 executed=1 deduped=0 elapsed=28555ms tests=0c765068d09f head=5458f4d44f41 dirty=1 tests-changed
  - draft-text-confirm FAIL exit=1
- 2026-12-05T18:13:57.152Z FAIL commands=0/2 executed=2 deduped=0 elapsed=755ms tests=f72da399dace head=5458f4d44f41 dirty=1 tests-changed
  - draft-text-confirm FAIL exit=4
  - draft-preview-migration CANCELLED exit=143
- 2026-12-05T18:15:17.795Z PASS commands=2/2 executed=2 deduped=0 elapsed=72489ms tests=f72da399dace head=5458f4d44f41 dirty=1 tests-changed
  - draft-text-confirm PASS exit=0
  - draft-preview-migration PASS exit=0
- 2026-12-05T18:18:11.197Z PASS commands=2/2 executed=2 deduped=0 elapsed=78143ms tests=13f898bbf62d head=5458f4d44f41 dirty=1 tests-changed
  - draft-text-confirm PASS exit=0
  - draft-preview-migration PASS exit=0
## TASK-005: Console 完成消息渲染与等待输入发送

- **Status**: done
- **Depends**: TASK-004
- **Source**: human-input-text-unification.frontend.design.md#42-流事件处理, human-input-text-unification.frontend.design.md#43-消息合并, human-input-text-unification.frontend.design.md#7-代码落点, human-input-text-unification.prd.md#FEAT-01, human-input-text-unification.prd.md#FEAT-05
- **Scenarios**: S-10, S-14, S-03
- **Spec-Refs**: frontend/harness-frontend, i18n/harness-i18n, im/harness-im, test/harness-test
- **Paths**: apps/console-platform/frontend/src/api/stream.ts, apps/console-platform/frontend/src/modules/webchat/runState.ts, apps/console-platform/frontend/src/modules/webchat/ChatPage.tsx, apps/console-platform/frontend/src/modules/webchat/types.ts, apps/console-platform/frontend/src/modules/webchat/components/ChatComposer.tsx, apps/console-platform/frontend/src/modules/webchat/components/MessageThread.tsx, apps/console-platform/frontend/src/modules/webchat/components/ConfirmationCard.tsx, apps/console-platform/frontend/src/modules/webchat/components/DraftCard.tsx, apps/console-platform/frontend/src/modules/webchat/components/RunActions.tsx, apps/console-platform/frontend/src/modules/webchat/services/webchatApi.ts, apps/console-platform/frontend/src/modules/webchat/task-center/ScheduleDetailPanel.tsx, apps/console-platform/frontend/src/modules/webchat/task-center/budget.ts, apps/console-platform/frontend/src/modules/webchat/webchat.css, apps/console-platform/frontend/src/locales/**, .code-flow/specs/frontend/harness-frontend.md, tests/frontend/test_capacity_webchat_reply_stream_state.py, tests/frontend/test_capacity_webchat_chat_route.py, tests/frontend/test_capacity_webchat_composer_uploads.py, tests/frontend/test_capacity_webchat_message_history_ui.py, tests/frontend/test_webchat_completed_message.py, tests/frontend/test_scheduled_v2_webchat_client.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "webchat-completed-message-ui",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/frontend/test_capacity_webchat_reply_stream_state.py", "tests/frontend/test_capacity_webchat_chat_route.py", "tests/frontend/test_capacity_webchat_composer_uploads.py", "tests/frontend/test_capacity_webchat_message_history_ui.py", "tests/frontend/test_webchat_completed_message.py", "tests/frontend/test_scheduled_v2_webchat_client.py"],
    "timeout": 420,
    "parallel": true
  },
  {
    "id": "webchat-typecheck",
    "argv": ["npm", "run", "typecheck", "--prefix", "apps/console-platform/frontend"],
    "timeout": 300,
    "parallel": false
  }
]
```

### Description

Console 把完成消息当普通消息追加，等待输入时输入框直接发送；确认卡与 Draft 卡从前端删除。

- `api/stream.ts`：解析 `message.completed`，产出 `completed-message` update（`data` 为 history 同形消息），校验 `role=ASSISTANT`/`text`/`seq`/`run_id`；非法载荷显式失败；返回 `resetReply: true`。
- `runState.ts`：新增 `run.completedMessages`；按 `(run_id, seq)` 去重追加；收到完成消息后清空当前流式正文与 `reply_generation`/`replySeq`，后续 delta 开新气泡；历史刷新后同一 `(run_id, seq)` 以历史条目为准。
- `ChatPage.tsx`：消息区渲染 `mergeMessages(history.items, run.completedMessages)`（`useMemo`，两段已按 seq 有序，用双指针合并，避免每次渲染重排）；思考占位的 `hasVisibleContent` 计入 `run.completedMessages`（题干到达即撤占位）；切换会话时清空 `completedMessages`；删除确认卡/`useConfirmationBinding`/`useConfirmationMessageId`/`cardPending`；`stopPrimary = runActive && run.status !== 'WAITING_INPUT'`。
- `ChatComposer.tsx`：删除 `cardPending`/`ComposerCardNote`；`WAITING_INPUT` 时发送为主操作。
- `MessageThread.tsx`：不再渲染 `ConfirmationCard`/`DraftCard`；`useStickToBottom` 去掉 `confirmationKey`。
- 删除 `ConfirmationCard.tsx`、`DraftCard.tsx`；`ScheduleDetailPanel` 需要的 `budgetEntries` 纯函数先移到非卡片模块（任务中心行为不变）；删除 `webchatApi.resumeRun` 与 confirmation/draft 类型、样式、词条。
- 同步更新前端契约测试：完成消息追加/去重、刷新不重复、等待输入可发送、无卡片、无 `/resume` 调用。

### Checklist

- [x] `message.completed` 解析、`resetReply` 与非法载荷失败
- [x] 完成消息按 `(run_id, seq)` 去重，与历史合并后只出现一次；合并结果 `useMemo`、题干到达即撤思考占位、切会话清空
- [x] 回答从新气泡开始，不与题干粘连
- [x] `WAITING_INPUT` 可发送，发送为主操作，无卡片拦截
- [x] `ConfirmationCard`/`DraftCard`/确认控制器/`cardPending`/`resumeRun`/相关类型样式删除
- [x] `budgetEntries` 移出待删模块，任务中心不受影响
- [x] 前端契约测试与 `npm run typecheck` 通过

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "frontend/harness-frontend",
    "ref": "RULE-004",
    "before": "聊天工作区切换到任务中心时必须保留当前对话控制器及流式执行，任务中心请求以身份与查询 generation 隔离，旧响应不得覆盖新视图。调度 Draft 使用独立的持久确认事件与 surface 确认动作，不能复用 Run interrupt/resume。任务中心只主动读取列表、详情与待处理，隐藏时停止刷新；所有 HTTP 与认证仍走共享客户端和模块服务层，成功操作后刷新服务端真相，不伪造最终状态。",
    "rule": "聊天工作区切换到任务中心时必须保留当前对话控制器及流式执行，任务中心请求以身份与查询 generation 隔离，旧响应不得覆盖新视图。调度 Draft 的预览是普通助手消息，确认/拒绝由后续 Run 的受门禁工具执行，用户只回复文本，不使用独立确认事件、卡片动作或 Run resume。任务中心只主动读取列表、详情与待处理，隐藏时停止刷新；所有 HTTP 与认证仍走共享客户端和模块服务层，成功操作后刷新服务端真相，不伪造最终状态。",
    "evidence": "前端设计 §2/§3.1/§4.4，PRD FEAT-04/FEAT-05"
  },
  {
    "id": "DELTA-002",
    "op": "add",
    "target": "frontend/harness-frontend",
    "rule": "完成消息与历史同源合并：聊天完成消息（题干/预览/回执）经 `message.completed` 追加到消息列表，与历史消息按 `(run_id, seq)` 去重；刷新、重连与重放都不得重复渲染；收到完成消息后当前流式正文重置，后续增量从新气泡开始。",
    "evidence": "前端设计 §4.2/§4.3，PRD FEAT-01/RISK-01，场景 S-10"
  }
]
```

### Log

- [2026-12-05] created
- [2026-12-05T13:58:57.037Z] started tests=6fa99fd2b190

### Verification

- 尚未执行
- 2026-12-05T13:59:38.875Z PASS commands=2/2 executed=2 deduped=0 elapsed=40449ms tests=6fa99fd2b190 head=321695f68640 dirty=1
  - webchat-completed-message-ui PASS exit=0
  - webchat-typecheck PASS exit=0
## TASK-006: 删除卡片与 resume 公共协议

- **Status**: done
- **Depends**: TASK-005
- **Source**: human-input-text-unification.backend.design.md#42-删除的公共契约, human-input-text-unification.backend.design.md#44-删除的-runtimegateway-路由, human-input-text-unification.prd.md#FEAT-05
- **Scenarios**: S-13, S-14, E-06, B-04
- **Spec-Refs**: api/harness-api, im/harness-im, frontend/harness-frontend, test/harness-test
- **Paths**: packages/contracts/src/muad_contracts/webchat.py, packages/contracts/src/muad_contracts/webchat_events.py, packages/contracts/src/muad_contracts/scheduling.py, apps/agent-runtime/src/muad_agent_runtime/api/runs.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_submission.py, apps/agent-runtime/src/muad_agent_runtime/application/run_resume.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_confirmation_resume.py, apps/agent-runtime/src/muad_agent_runtime/application/public_events.py, apps/agent-runtime/src/muad_agent_runtime/application/webchat_history.py, apps/im-gateway/src/muad_im_gateway/api/webchat.py, apps/im-gateway/src/muad_im_gateway/application/webchat_service.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/application/webchat_streams.py, apps/im-gateway/src/muad_im_gateway/application/sse.py, apps/im-gateway/src/muad_im_gateway/application/stream_renderer.py, apps/im-gateway/src/muad_im_gateway/application/progress.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/inbound_schedules.py, apps/im-gateway/src/muad_im_gateway/main.py, apps/im-gateway/src/muad_im_gateway/metrics.py, packages/contracts/src/muad_contracts/__init__.py, .code-flow/specs/api/harness-api.md, docs/基础文档/07-跨模块接口与协议.md, docs/基础文档/08-关键流程时序与状态机.md, docs/operations/bff-agent-integration.md, docs/operations/im-channel-playbook.md, docs/mssw-channel/README.md, docs/configuration-inventory.csv, scripts/regen_config_inventory.py, tests/gateway/test_capacity_webchat_gateway_sse.py, tests/gateway/test_stream_renderer.py, tests/agent_runtime/test_runs_api.py, tests/contracts/test_capacity_webchat_event_contracts.py, tests/frontend/test_scheduled_v2_webchat_client.py, tests/gateway/test_scheduled_v2_wecom_flow.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "card-protocol-removed",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/gateway/test_capacity_webchat_gateway_sse.py", "tests/gateway/test_stream_renderer.py", "tests/agent_runtime/test_runs_api.py", "tests/contracts/test_capacity_webchat_event_contracts.py", "tests/frontend/test_scheduled_v2_webchat_client.py"],
    "timeout": 420,
    "parallel": true
  }
]
```

### Description

删除确认卡与 Draft 卡的公共协议，BFF 只依赖普通消息、`message.completed` 与 `run.stage`。

- 契约：删除 `WebchatConfirmation`/`WebchatConfirmationOption`/`WebchatConfirmationEvent`、`WebchatResumeRequest`、`WebchatScheduleDraftReady`、`WebchatActiveRun.confirmation`、历史消息 `draft`/`draft_status`、`SCHEDULE_CONFIRM_COMMAND`。
- Runtime：删除 `POST /v1/runs/{run_id}/resume` 与 `resume()`；删除 `CARD_REQUIRED`、`parse_structured_answer`/`StructuredHumanAnswer`、`ConfirmationBinding`、`confirmation_view`/`confirmation_selection`；`public_events`/`webchat_history` 删除 confirmation/draft 投影与 `QUESTION_STREAM_TYPES` 的旧事件分支；`run_submission` 不再写 resume endpoint。
- Gateway：删除 `/api/v1/webchat/runs/{run_id}/resume`、`runtime_client.resume_run`、`webchat_service.resume_run`；删除 `confirmation.required`/`schedule.draft.ready` 白名单与 projector；`stream_renderer`/`progress` 删除旧问题事件分支（`awaiting_input` 由 `run.stage=WAITING_INPUT` 覆盖）；`inbound` 删除 `/confirm <draft_id>` 命令分支（`HUMAN_INPUT_INVALID` 纠错分支仅保留给结构性冲突，文案随宽松口径更新）；删除 `inbound_schedules.ChatScheduleService` 及 `main.py` 装配；`sse.KNOWN_EVENT_TYPES` 与 metrics 词表同步。
- 普通 `POST /v1/runs` 继续承担“等待中输入答案”的 resume 语义。
- 文档：更新跨模块协议、关键流程、BFF 接入与企微 playbook 中的卡片/`/resume`/`/confirm` 描述；`scripts/regen_config_inventory.py` 重建 `docs/configuration-inventory.csv`。
- 旧卡片数据不迁移；开发库旧等待 Run 取消/过期或清库（B-04 只验证不崩溃、不伪成功）。

### Checklist

- [x] 契约中的确认卡/Draft 卡/resume DTO 与事件类型全部删除
- [x] Runtime `/resume` 路由与方法删除，普通消息续接不受影响
- [x] Gateway resume 路由与旧事件分支删除，`run.stage` 仍驱动等待状态
- [x] `/confirm <draft_id>` 命令分支与 `ChatScheduleService` 装配删除；`HUMAN_INPUT_INVALID` 纠错分支保留且文案与新口径一致
- [x] `api/harness-api` 的 SSE 契约说明去掉 `/v1/runs/{id}/resume`；文档与配置清单同步，代码检索无残留
- [x] 声明测试通过

### Spec Delta

```json
[]
```

### Log

- [2026-12-05] created
- [2026-12-05T14:41:34.420Z] started tests=bf76f3e146a6

### Verification

- 尚未执行
- 2026-12-05T14:42:36.552Z PASS commands=1/1 executed=1 deduped=0 elapsed=52979ms tests=bf76f3e146a6 head=b8911e3e9ae7 dirty=1
  - card-protocol-removed PASS exit=0
## TASK-007: 全链路回归与规范收口

- **Status**: done
- **Depends**: TASK-006
- **Source**: human-input-text-unification.backend.design.md#8-测试设计, human-input-text-unification.frontend.design.md#8-测试设计, human-input-text-unification.prd.md#FEAT-06, human-input-text-unification.prd.md#FEAT-07
- **Scenarios**: S-01, S-02, S-03, S-04, S-05, S-06, S-07, S-08, S-09, S-10, S-11, S-12, S-13, S-14, S-15, S-16, E-01, E-02, E-03, E-04, E-05, E-06, E-07, E-08, E-09, B-01, B-02, B-03, B-04
- **Spec-Refs**: api/harness-api, im/harness-im, memory/harness-memory, worker/harness-worker, frontend/harness-frontend, test/harness-test, arch/harness-arch
- **Paths**: tests/agent_runtime/test_capacity_webchat_runtime_wiring.py, tests/gateway/test_capacity_webchat_gateway_wiring.py, tests/frontend/test_capacity_webchat_frontend_wiring.py, tests/architecture/test_channel_neutrality.py, tests/test_configuration_inventory.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "cross-service-regression",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_capacity_webchat_runtime_wiring.py", "tests/gateway/test_capacity_webchat_gateway_wiring.py", "tests/frontend/test_capacity_webchat_frontend_wiring.py", "tests/architecture/test_channel_neutrality.py", "tests/test_configuration_inventory.py"],
    "timeout": 600,
    "parallel": true
  }
]
```

### Description

跨服务回归与收口：确认三端协议、受理身份、消息去重与文档/配置一致，残留清零。

- 跑 Runtime/Gateway/Console 的接线测试与架构检查，确认核心域无渠道专有字样、无卡片协议残留。
- 代码检索：`confirmation.required`、`CARD_REQUIRED`、`schedule.draft.ready`、`/confirm `、`resumeRun`/`/resume` 在 `apps/`、`packages/`、`config/`、`docs/` 中不再作为活协议出现（归档/历史文档除外）。
- 配置清单与文档一致性测试通过；`docs/configuration-inventory.csv` 已按脚本重建。
- 人工浏览器验收按 `human-input-text-unification.scenarios.md` 在真实构建产物上执行；本 TASK 只负责机器可验证部分与场景登记，不伪造浏览器结果。

### Checklist

- [x] Runtime/Gateway/Console 接线测试通过
- [x] 通道中立与配置清单检查通过
- [x] 卡片/resume 活协议检索无残留
- [x] 场景清单已交接人工验收，实际结果如实登记
- [x] 声明测试通过

### Spec Delta

```json
[]
```

### Log

- [2026-12-05] created
- [2026-12-05T14:46:22.708Z] started tests=259718e95f70
- [2026-12-05] 浏览器场景（S-01…S-16、E-01…E-06、B-01…B-04）已交接用户人工验收，`scenarios.md` 的「实际结果」保持「待执行」，本 TASK 未伪造浏览器结果。

### Verification

- 尚未执行
- 2026-12-05T15:08:58.268Z PASS commands=1/1 executed=1 deduped=0 elapsed=34683ms tests=259718e95f70 head=94cd1498cca5 dirty=1
  - cross-service-regression PASS exit=0
