---
{"version":1,"requirement":"wecom-run-human-input"}
---
# Tasks: wecom-run-human-input

<!--
一个需求一份任务文档。每个 TASK 使用一个 `## TASK-NNN: 标题` 段。
本计划基于 PRD v0.8、后端设计 v0.7、前端设计 v0.7、场景 v0.7。
-->

## TASK-001: 回答/关闭事实与单一挂起

- **Status**: done
- **Depends**:
- **Source**: wecom-run-human-input.backend.design.md#33-agent-回答与关闭事实, wecom-run-human-input.prd.md#FEAT-04
- **Scenarios**: S-01, S-02, S-03, S-06, B-02, B-04
- **Spec-Refs**: memory/harness-memory, persistence/harness-data, snapshot/harness-snapshot, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/context_builder.py, apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/agent-runtime/src/muad_agent_runtime/application/run_resume.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_deadline.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_confirmation_resume.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_confirmation_outcome.py, apps/agent-runtime/src/muad_agent_runtime/infrastructure/models/runtime.py, migrations/versions/**, tests/agent_runtime/test_human_input_resolution_context.py, tests/agent_runtime/test_memory_redesign_confirmation.py, tests/agent_runtime/test_runs_api.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "context-facts",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_human_input_resolution_context.py", "tests/agent_runtime/test_memory_redesign_confirmation.py", "tests/agent_runtime/test_runs_api.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

为有效回答、取消和到期写可重放的 canonical 事实，并把事实投影进模型上下文；同一 Run 只允许一个待答问题。

- 有效回答写 `HUMAN_INPUT_RESOLVED(ANSWERED)`，带题目、`selections`、自定义文本和中断身份。
- 取消/到期写 `CANCELLED/EXPIRED`；记忆确认补 `MEMORY_CONFIRMATION_RESOLVED(CANCELLED)`，禁止复活终态。
- 模型 note 只进入上下文，不进入用户可见历史/SSE；有效回答与最近用户消息合并，保持请求以 user 结尾。
- 把新事件加入 `HISTORY_EVENT_TYPES` 和 `canonical_event` history 部分索引，补迁移。
- `HumanQuestion` 与 `MemoryConfirmationService` 共享一个 Run 级挂起槽，第二个挂起显式失败。

### Checklist

- [x] `HUMAN_INPUT_RESOLVED` 在消费中断的同一事务写入，单选也保存 `selections`，自由文本/自定义按设计标注
- [x] `context_builder` 读取新事件并生成固定 note；不新增用户可见消息、SSE 白名单或 WebChat 卡片行为
- [x] 取消/到期对 `HUMAN_INPUT` 和 `MEMORY_CONFIRMATION` 写关闭事实，终态不可被回答复活
- [x] `HISTORY_EVENT_TYPES` 与 history 部分索引同步，迁移可回滚
- [x] 同一 Run 第二个挂起请求显式失败，覆盖记忆确认与 `ask_user` 并发 stage
- [x] 更新/新增测试覆盖有效回答、停止、到期、连续两题和单一挂起

### Spec Delta

```json
[]
```

### Log

- [2026-12-04] created
- [2026-12-04T06:13:37.405Z] started tests=9fca7026e32b

### Verification

- 尚未执行
- 2026-12-04T06:36:57.708Z PASS commands=1/1 executed=1 deduped=0 elapsed=77846ms tests=9fca7026e32b head=61deb6ed1ad3 dirty=1
  - context-facts PASS exit=0
## TASK-002: 文本答题解析、校验与纠错

- **Status**: done
- **Depends**: TASK-001
- **Source**: wecom-run-human-input.backend.design.md#31-解析与展示, wecom-run-human-input.backend.design.md#32-所有权校验与幂等, wecom-run-human-input.backend.design.md#34-错误封套, wecom-run-human-input.prd.md#FEAT-02
- **Scenarios**: S-02, S-03, S-06, B-01, B-03
- **Spec-Refs**: im/harness-im, api/harness-api, memory/harness-memory, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_resume.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/agent-runtime/src/muad_agent_runtime/application/checkpoint.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, config/api-messages.yaml, packages/contracts/src/muad_contracts/scheduling.py, tests/agent_runtime/test_human_input_parser.py, tests/agent_runtime/test_runs_api.py, tests/gateway/test_human_input_error_render.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "parser-and-errors",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_human_input_parser.py", "tests/agent_runtime/test_runs_api.py", "tests/gateway/test_human_input_error_render.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

把企微文本回答改为确定性的加法解析，并在取凭据/写历史前完成预校验；锁内复核同一中断后一次性消费。

- 解析顺序：`选 3`/`第3个`/裸 `3`/唯一精确 label；多选支持中英文逗号和换行；`allow_custom` 只在数字歧义时要求 `答 N`。
- 文本渠道不展示/不接受原始 option ID；单选也保存解析后的 selection。
- 无效输入返回 `HUMAN_INPUT_INVALID` 或 `HUMAN_INPUT_CLOSED`，携带最小题目/候选数据；Gateway 读取错误 `data` 并在触发消息下回复。
- 无效输入不写 `USER_MESSAGE`、不消费中断、不触发模型。

### Checklist

- [x] 实现位置解析、自然编号、唯一 label、多选和自定义规则；越界/非法输入明确拒绝
- [x] 预校验在取模型凭据和写入用户消息前完成；锁内复核同一中断、截止时间和取消标记
- [x] `resolution_json` 保存 `input` 与 `selections`，单选不再只写 input
- [x] 新增 `HUMAN_INPUT_INVALID/CLOSED` 错误封套；Gateway `create_run` 读取 `data` 渲染纠错
- [x] 纠错回执在触发消息的 ReplySession 下发送；不得重新主动投递问题
- [x] 覆盖自然编号、数字型 ID、label、多选、自定义、无效回答不消费、幂等和并发

### Spec Delta

```json
[]
```

### Log

- [2026-12-04] created
- [2026-12-04T07:13:34.229Z] started tests=29345b629aff

### Verification

- 尚未执行
- 2026-12-04T07:28:12.729Z PASS commands=1/1 executed=1 deduped=0 elapsed=25412ms tests=29345b629aff head=120025497aba dirty=1
  - parser-and-errors PASS exit=0
## TASK-003: 企微问题单一投递、发送前校验与泵唤醒

- **Status**: done
- **Depends**: TASK-002
- **Source**: wecom-run-human-input.backend.design.md#2-出站与等待, wecom-run-human-input.prd.md#FEAT-01
- **Scenarios**: S-01, E-01, E-03
- **Spec-Refs**: im/harness-im, api/harness-api, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/agent-runtime/src/muad_agent_runtime/application/checkpoint.py, apps/agent-runtime/src/muad_agent_runtime/application/channel_notifications.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery.py, apps/agent-runtime/src/muad_agent_runtime/application/message_delivery_pump.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/stream_renderer.py, apps/im-gateway/src/muad_im_gateway/application/progress.py, packages/contracts/src/muad_contracts/delivery.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/gateway/test_capacity_webchat_gateway_delivery.py, tests/gateway/test_scheduled_v2_wecom_flow.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "single-delivery",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_human_question_single_delivery.py", "tests/gateway/test_capacity_webchat_gateway_delivery.py", "tests/gateway/test_scheduled_v2_wecom_flow.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

企微待确认正文只由持久出站发送；SSE 只停段、flush 已输出正文并 abort，不负责最终收尾；普通文本只进聊天 Run。补上投递唤醒和发送前有效性校验，避免重复、过期或已关闭问题继续发送。

- 首条提示展示题目、编号候选、回复格式和 `/stop`；记忆提示保留完整候选、确认方式和 `/stop`；文本渠道不展示原始 option ID。
- 同一个 `HUMAN_QUESTION` 只登记一份持久投递；Gateway 不再从 `interrupt.required`/`memory.confirmation_required` 写正文或补发。
- 提交后唤醒本进程投递泵，按唯一键点查；满载回落持久队列；唤醒丢失由周期扫描补查。
- 发送前校验中断 WAITING、Run 等待、未取消、未过期；已关闭落不可重试终态。
- 固定提示按回复 locale 从消息目录读取。

### Checklist

- [x] 企微问题只登记一份持久出站，交付键稳定；SSE 只 flush/abort，最终收尾由持久投递负责，不写问题正文
- [x] 题目/编号/`/stop` 排版与解析器一致；记忆提示同样带退出方式；不展示原始 ID
- [x] 投递泵支持有界唤醒、唯一键点查、满载回落和周期补查
- [x] 发送前校验中断/Run/取消/期限；已关闭不重试，发送结果未知沿用原状态机
- [x] 覆盖 SSE + 持久投递同中断只发一条、重放、过期、取消和空正文
- [x] 固定文案从消息目录取值，不在代码硬编码中文

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "im/harness-im",
    "rule": "有持久出站能力的入口，待确认正文只由 Runtime 投递泵按稳定交付键发送并负责最终收尾；SSE/StreamRenderer 只停段、flush 已输出正文并 abort，不得写、补发问题正文或抢先 finish。普通文本只进入聊天 Run，不恢复隐式后台回答分流。固定提示仍按 RULE-012 本地化。",
    "evidence": "PRD FEAT-01/FEAT-02 与后端设计 §2：单一投递、普通文本只进聊天 Run。"
  }
]
```

### Log

- [2026-12-04] created
- [2026-12-04T07:28:24.364Z] started tests=0a174ec1d63d

### Verification

- 尚未执行
- 2026-12-04T07:47:23.403Z PASS commands=1/1 executed=1 deduped=0 elapsed=10754ms tests=0a174ec1d63d head=81ddb14e5b19 dirty=1
  - single-delivery PASS exit=0
## TASK-004: ASYNC Skill 契约、触发前校验与确认

- **Status**: done
- **Depends**:
- **Source**: wecom-run-human-input.backend.design.md#36-async-skill-触发前契约校验与确认, wecom-run-human-input.prd.md#FEAT-06
- **Scenarios**: S-04, S-07, E-06
- **Spec-Refs**: artifact/harness-skill, worker/harness-worker, test/harness-test
- **Paths**: apps/console-platform/backend/src/muad_console_platform/infrastructure/skill_validator.py, packages/skill-sdk/src/muad_skill_sdk/skill_package.py, packages/agent-core/src/muad_agent_core/skill/**, packages/contracts/src/muad_contracts/skill_invocation.py, apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/async_tools/operations.py, apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-worker/src/muad_agent_worker/application/agentic/run.py, apps/agent-worker/src/muad_agent_worker/application/agentic/skill_router.py, apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py, tests/console_skill/test_import_api.py, tests/sdk/test_skill_package.py, tests/agent_runtime/test_async_skill_preflight.py, tests/agent_worker/test_scheduled_v2_agentic_adapter.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "skill-contract",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/console_skill/test_import_api.py", "tests/sdk/test_skill_package.py", "tests/agent_runtime/test_async_skill_preflight.py", "tests/agent_worker/test_scheduled_v2_agentic_adapter.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

所有可执行 Skill 必须有 `invocation_contract`；对话触发的 ASYNC Skill 在创建 ToolOperation/Task 前完成契约校验，参数不合法不创建 Task；校验通过后由聊天确认再触发。

- 导入/激活期校验契约；缺失/非法不进入可执行目录，不做“缺契约跳过”兼容。
- 复用 `skill_tools._guard_invocation` / `validate_skill_invocation`，抽成共享 helper；ASYNC `reserve_operation` 在创建 Operation/Task 前调用。
- 缺参、类型/枚举错、未知字段、多个 tool 未指定返回带 field/reason 的 `ToolError`；不创建 Task。
- 参数合法后 Agent 展示摘要并用聊天 `ask_user` 确认；不引入服务端确认令牌。
- ASYNC 默认入口契约只在 `reserve_operation` 创建 Operation/Task 前校验；Worker `SkillExecutionRouter.validate_input` 只覆盖 AGENTIC 分支；直接 SKILL 执行期非法参数确定性失败，不用 `ask_user` 补参。

### Checklist

- [x] Skill 导入/激活校验强制 `invocation_contract`；`load_skill.manifest` 保留契约；纯指令/MCP-only 不受影响
- [x] 抽出共享 contract guard，SYNC 与 ASYNC 使用同一 `validate_skill_invocation` 语义
- [x] ASYNC `reserve_operation` 在创建 Operation/Task 前校验 input/argv/tool；非法不落 Task
- [x] 触发前参数摘要/确认走 prompt + 聊天 `ask_user`；不新增确认状态机
- [x] ASYNC 参数在 `reserve_operation` 执行边界校验；直接 SKILL 执行期非法参数确定性失败，不进入 `WAITING_HUMAN`
- [x] 覆盖缺契约导入、缺参/类型/枚举/tool 未指定、合法参数触发、Worker 二次失败

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "update",
    "target": "artifact/harness-skill",
    "ref": "RULE-004",
    "before": "可执行 Skill 可在 SKILL.md frontmatter 声明 invocation_contract（version、invocation=argv|stdin、参数 schema）；定时任务新 Draft 必须声明，对话直接调用有声明时校验；契约随不可变 artifact 版本冻结，导入链路必须保留，缺失或非法时不得进入调度。",
    "rule": "可执行 Skill 必须在 SKILL.md frontmatter 声明 invocation_contract（version、invocation=argv|stdin、参数 schema）；定时任务新 Draft 和对话直接调用（含 ASYNC）都必须声明并校验；契约随不可变 artifact 版本冻结，导入链路必须保留；缺失或非法时不得进入可执行目录或调度。纯指令/MCP-only Skill 不执行，不需要契约。",
    "evidence": "PRD FEAT-06 与后端设计 §3.6：所有可执行 Skill 必须先校验再触发。"
  },
  {
    "id": "DELTA-002",
    "op": "update",
    "target": "artifact/harness-skill",
    "ref": "RULE-005",
    "before": "对话直接调用 Skill 时，若默认入口声明 invocation_contract，必须在启动子进程或提交异步操作前按同一通道/参数 schema 校验；失败返回 SKILL_INVOCATION_INVALID（retryable=true）且不启动执行；load_skill.manifest 返回 entrypoint 与 invocation_contract；无契约时保持现有行为。不存在辅助脚本绕过入口。",
    "rule": "对话直接调用 Skill 时，必须在启动子进程或提交异步操作前按同一通道/参数 schema 校验；失败返回 SKILL_INVOCATION_INVALID（retryable=true）且不启动执行；load_skill.manifest 返回 entrypoint 与 invocation_contract；可执行 Skill 无契约或契约非法时一律失败，不再保持无契约行为。不存在辅助脚本绕过入口。",
    "evidence": "PRD FEAT-06 与后端设计 §3.6：ASYNC 提交前 preflight，避免参数问题进入后台。"
  }
]
```

### Log

- [2026-12-04] created
- [2026-12-04T06:37:29.728Z] started tests=e453b66ad4e9

### Verification

- 尚未执行
- 2026-12-04T07:04:13.530Z PASS commands=1/1 executed=1 deduped=0 elapsed=42958ms tests=e453b66ad4e9 head=09562e5f3ce6 dirty=1
  - skill-contract PASS exit=0
## TASK-005: WebChat 卡片身份、旧题抑制与 SSE 恢复

- **Status**: done
- **Depends**: TASK-001, TASK-002
- **Source**: wecom-run-human-input.backend.design.md#32-所有权校验与幂等, wecom-run-human-input.backend.design.md#2-出站与等待, wecom-run-human-input.frontend.design.md#2-组件和状态, wecom-run-human-input.prd.md#FEAT-03
- **Scenarios**: S-05, E-02, B-01, B-02
- **Spec-Refs**: im/harness-im, frontend/harness-frontend, i18n/harness-i18n, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/webchat_history.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_resume.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/webchat_service.py, apps/console-platform/frontend/src/modules/webchat/**, tests/agent_runtime/test_webchat_human_binding.py, tests/gateway/test_capacity_webchat_gateway_delivery.py, tests/frontend/test_capacity_webchat_run_actions_ui.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "webchat-card",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_webchat_human_binding.py", "tests/gateway/test_capacity_webchat_gateway_delivery.py", "tests/frontend/test_capacity_webchat_run_actions_ui.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

WebChat 卡片从实时事件和详情恢复同一待答投影；普通提问的 `submission_id + source_event_id` 在锁内绑定；旧卡不能消费下一题；SSE 回放只对含提问事件的批次做有界有效性查询。

- 普通提问用中断 ID 对应 `submission_id`/`source_event_id`；记忆继续用原提案身份。
- 预检返回被校验的具体中断 ID；锁内复核同一题仍 WAITING。A 已答完、B 已挂起时旧答案不能落到 B。
- 锁内同时匹配原 Run、原中断、当前 WAITING、期限和卡片身份；旧卡显式失效。
- SSE 回放过滤已过期卡片；已关闭卡片由提交时的 closed 错误和一次详情刷新收敛，不为每帧新增 Runtime 查询。
- 前端卡片用 `runId + submission_id + source_event_id` 约束请求；旧卡锁定、刷新后恢复当前卡；不新增轮询。

### Checklist

- [x] Generic `HUMAN_INPUT` 的卡片身份在续跑锁内逐项匹配；旧卡不消费下一题
- [x] 记忆确认继续按原 proposal 身份校验；重复提交幂等
- [x] SSE 回放把有效性检查用于普通提问，仅含提问事件的批次做一次有界查询
- [x] 前端卡片身份、提交控制器、停止/刷新状态复用现有组件，不新增请求/轮询
- [x] 覆盖旧卡、并发提交、取消/到期、刷新/重连和记忆/普通题混合

### Spec Delta

```json
[]
```

### Log

- [2026-12-04] created
- [2026-12-04T07:47:35.532Z] started tests=9b97731b3aa2

### Verification

- 尚未执行
- 2026-12-04T07:49:51.799Z PASS commands=1/1 executed=1 deduped=0 elapsed=11353ms tests=9b97731b3aa2 head=7119dd16ac02 dirty=1
  - webchat-card PASS exit=0
## TASK-006: 任务异常 Human 查询与对话回答

- **Status**: done
- **Depends**: TASK-004
- **Source**: wecom-run-human-input.backend.design.md#37-任务异常-human-交互的对话修复, wecom-run-human-input.prd.md#FEAT-07
- **Scenarios**: S-08, E-07
- **Spec-Refs**: worker/harness-worker, api/harness-api, im/harness-im, frontend/harness-frontend, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py, apps/agent-runtime/src/muad_agent_runtime/application/task_client.py, apps/agent-worker/src/muad_agent_worker/api/tasks.py, apps/agent-worker/src/muad_agent_worker/application/human_interactions.py, apps/agent-worker/src/muad_agent_worker/delivery/service.py, apps/agent-worker/src/muad_agent_worker/delivery/messages.py, packages/contracts/src/muad_contracts/scheduling.py, packages/contracts/src/muad_contracts/tasks.py, tests/agent_runtime/test_task_pending_human_answer.py, tests/agent_worker/test_scheduled_v2_human.py, tests/agent_worker/test_scheduled_v2_human_races.py, tests/gateway/test_human_question_delivery_filter.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "task-human",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_task_pending_human_answer.py", "tests/agent_worker/test_scheduled_v2_human.py", "tests/agent_worker/test_scheduled_v2_human_races.py", "tests/gateway/test_human_question_delivery_filter.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

任务合法创建后，运行中只在异常决策时保留 Human；聊天可以查看 `pending_human` 并通过 `answer_task` 回答，Worker 恢复同一个 Execution。完整后台问题不再推企微。

- `list_tasks` 返回 `status`（`WAITING_EXTERNAL` 另带 `wait_kind`）；`get_task` 仅在 `WAITING_HUMAN` 返回最小 `pending_human`（interaction id、question、input_schema、deadline），不返回回答正文/timeline 全文。
- 新增 `answer_task` 工具：`task_id` + `interaction_id` + `response`（空 schema 用 `{"answer":"..."}`）；Runtime 调 Worker respond，并在 Worker 回答事务内、变更执行状态前交叉核对 `task_id`；CAS/幂等/owner/时效/终态校验沿用既有实现。
- 成功后 interaction RESOLVED、execution QUEUED、`lease_epoch+1`/`resume_count+1`，从原 checkpoint 恢复；不新建 Task。
- Worker 投递侧对 IM/企微的 `HUMAN_QUESTION` 过滤或降级为不含问题正文的短提醒；任务中心保留完整问题。
- 不引入 `/answer-task` 命令，不恢复 `/v1/human-routing`。

### Checklist

- [x] Worker task detail 暴露受控 `pending_human`；Runtime `get_task` 保留，`list_tasks` 返回 `status`（`WAITING_EXTERNAL` 另带 `wait_kind`）
- [x] `answer_task` 工具 schema/校验/幂等键落地；自由文本用 `{"answer":"..."}`，结构化按 schema
- [x] Worker respond 恢复同一 Execution；终态/超时/取消拒绝，不复活
- [x] IM `HUMAN_QUESTION` 不投完整问题；短提醒/任务中心只保留可发现入口
- [x] 不新增 `/answer-task`/human routing；任务中心现有回答路径不回归
- [x] 覆盖 pending 查询、自由文本/结构化回答、幂等、owner、超时/取消、IM 过滤

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "worker/harness-worker",
    "rule": "聊天触发的 ASYNC SKILL 只在运行中异常决策时保留 Human 交互；参数问题必须在触发前由 invocation_contract preflight 拦截。任务详情向聊天暴露最小 pending_human（interaction_id、question、input_schema、deadline_at）；聊天回答通过 answer_task 复用既有 respond CAS/幂等，恢复同一个 Execution，不新建 Task。IM 入口不得投递完整后台问题，只保留任务中心或短提醒。",
    "evidence": "PRD FEAT-07 与后端设计 §3.7：异常 Human 对话修复、任务中心兜底、IM 不投完整问题。"
  }
]
```

### Log

- [2026-12-04] created
- [2026-12-04T07:50:02.542Z] started tests=f90b1cd056d6

### Verification

- 尚未执行
- 2026-12-04T07:57:57.996Z PASS commands=1/1 executed=1 deduped=0 elapsed=15429ms tests=f90b1cd056d6 head=745dbdbb0831 dirty=1
  - task-human PASS exit=0
## TASK-007: 运行中消息终态等待与 RUN_BUSY 文案

- **Status**: done
- **Depends**:
- **Source**: wecom-run-human-input.backend.design.md#35-运行中消息, wecom-run-human-input.prd.md#FEAT-05
- **Scenarios**: E-04, E-05
- **Spec-Refs**: api/harness-api, im/harness-im, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, config/api-messages.yaml, tests/agent_runtime/test_run_finalization_wait.py, tests/gateway/test_run_busy_activity_copy.py, tests/test_error_catalog.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "busy-boundary",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_run_finalization_wait.py", "tests/gateway/test_run_busy_activity_copy.py", "tests/test_error_catalog.py"],
    "timeout": 300,
    "parallel": true
  }
]
```

### Description

用户看到最终回答后发下一条时，先在 `RUN_BUSY` 前做一次短复核；真正 RUNNING/WAITING_TOOL 才拒绝，并用 IM 专用文案说明上一条未结束、新消息未处理。

- `_resume_active` 只对 RUNNING 做一次短复核；变为终态则回到受理循环按新消息创建 Run。补取 Console 材料前先结束读事务/释放指针行锁，再在写事务中完成受理。只有受理时已经是 WAITING_INPUT 才续跑；等待期间才出现的问题不消费这条消息。`WAITING_TOOL`/`CREATED` 直接 `RUN_BUSY`，不消耗等待预算。
- 等待不持行锁/连接，不写 `USER_MESSAGE`、不建 Run、不调模型；预算由配置控制。
- 网页面等待输入时，普通消息入口不消费卡片；输入框只保留草稿和停止，回答只走绑定卡片的 `/resume`。
- 确定性业务拒绝用稳定交付键登记终态回执，入队成功即 ACK；回执发送失败只重试回执，不重跑原消息。
- Gateway 对 IM 新消息 `RUN_BUSY` 使用 `run_busy_new_message` 活动文案，优先于 Runtime 通用 rendered message；通用 `RUN_BUSY` 保持简短。
- 不新增 follow-up 表、队列或轮询。

### Checklist

- [x] 实现短复核：终态后按新消息受理；受理时已 WAITING_INPUT 才续跑；等待期间才出现的问题不消费消息；仍活跃返回 busy
- [x] 等待不持锁/连接，不提前写消息/建 Run/调模型；预算可配置
- [x] IM 专用 `run_busy_new_message` 文案与 Gateway 映射生效；通用错误码保持简短
- [x] 覆盖 finalization 窗口、长任务忙碌、旧回答归属、无新 Run 和无队列
- [x] 更新 `tests/test_error_catalog.py` 文案语义断言

### Spec Delta

```json
[]
```

### Log

- [2026-12-04] created
- [2026-12-04T07:05:04.044Z] started tests=13e673cbe33e

### Verification

- 尚未执行
- 2026-12-04T07:13:19.535Z PASS commands=1/1 executed=1 deduped=0 elapsed=11068ms tests=13e673cbe33e head=bdc6541ceef2 dirty=1
  - busy-boundary PASS exit=0
## TASK-008: 深度 review 修复：受理边界、卡片过期与回执

- **Status**: done
- **Depends**: TASK-007
- **Source**: 2026-12-05 深度 review（受理材料回填、WebChat 过期卡片、终态等待预算、跨 Run 回答、回执入队失败、MSSWWEB 统一协议、普通文本分流、到期唤醒、纠错文案）
- **Scenarios**: E-04, E-05, B-02, S-05
- **Spec-Refs**: api/harness-api, im/harness-im, frontend/harness-frontend, i18n/harness-i18n, persistence/harness-data, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/event_tail_hub.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_confirmation_expiry.py, apps/agent-runtime/src/muad_agent_runtime/application/memory_confirmation_resume.py, apps/agent-runtime/src/muad_agent_runtime/application/human_input_parser.py, apps/agent-runtime/src/muad_agent_runtime/api/runs.py, apps/agent-runtime/src/muad_agent_runtime/api/human_routing.py, apps/agent-runtime/src/muad_agent_runtime/application/human_routing.py, apps/agent-runtime/src/muad_agent_runtime/api/deps.py, apps/agent-runtime/src/muad_agent_runtime/main.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/runtime_client.py, apps/im-gateway/src/muad_im_gateway/channels/routed.py, apps/im-gateway/src/muad_im_gateway/infrastructure/dedupe.py, apps/console-platform/frontend/src/modules/webchat/ChatPage.tsx, apps/console-platform/frontend/src/modules/webchat/components/ChatComposer.tsx, apps/console-platform/frontend/src/modules/webchat/components/ConfirmationCard.tsx, config/api-messages.yaml, docs/mssw-channel/README.md, docs/operations/bff-agent-integration.md, tests/agent_runtime/test_run_finalization_wait.py, tests/agent_runtime/test_runs_api.py, tests/agent_runtime/test_capacity_webchat_run_controls.py, tests/agent_runtime/test_human_input_parser.py, tests/gateway/test_inbound.py, tests/gateway/test_human_input_error_render.py, tests/gateway/test_scheduled_v2_wecom_flow.py, tests/frontend/test_capacity_webchat_composer_uploads.py, tests/frontend/test_capacity_webchat_run_actions_ui.py, tests/test_error_catalog.py, apps/im-gateway/src/muad_im_gateway/application/inbound_schedules.py, apps/im-gateway/src/muad_im_gateway/main.py, apps/agent-runtime/src/muad_agent_runtime/application/task_client.py, packages/contracts/src/muad_contracts/scheduling.py, packages/contracts/src/muad_contracts/enums.py, packages/contracts/src/muad_contracts/__init__.py, apps/console-platform/frontend/src/locales/zh-CN.json, apps/console-platform/frontend/src/locales/en-US.json, tests/agent_runtime/test_memory_redesign_supervisor.py, tests/contracts/test_capacity_webchat_chat_contracts.py, tests/agent_runtime/test_scheduled_v2_human_routing.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "review-fixes",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_run_finalization_wait.py", "tests/agent_runtime/test_runs_api.py", "tests/agent_runtime/test_capacity_webchat_run_controls.py", "tests/agent_runtime/test_human_input_parser.py", "tests/agent_runtime/test_memory_redesign_confirmation.py", "tests/agent_runtime/test_memory_redesign_supervisor.py", "tests/contracts/test_capacity_webchat_chat_contracts.py", "tests/gateway/test_inbound.py", "tests/gateway/test_human_input_error_render.py", "tests/gateway/test_scheduled_v2_wecom_flow.py", "tests/frontend/test_capacity_webchat_composer_uploads.py", "tests/frontend/test_capacity_webchat_run_actions_ui.py", "tests/test_error_catalog.py"],
    "timeout": 600,
    "parallel": true
  }
]
```

### Description

修复 2026-12-05 深度 review 确认的问题，保持统一结构化协议：MSSWWEB 与 WebChat 走同一份 `answer_kind`/`option_ids`/`custom_text`，不做 legacy 适配层。

- 受理循环：旧 Run 在预检后、循环首轮前进入终态时也必须补取 Console 材料；等待终态后出现的新 Run 不得消费先前消息。
- 终态等待使用配置预算，不写死 500ms；等待阶段单独计量，不混入写事务。
- WebChat 只有**有效**卡片阻止发送/上传；过期卡片恢复普通输入并显示设计文案。
- 确定性拒绝的回执入队失败不释放去重占位，原消息不重跑。
- 移除普通文本的 `/v1/human-routing` 分流；任务异常回答只走 `answer_task`。
- 记忆确认到期提交后唤醒追尾订阅者；旧卡拒绝返回实际关闭原因。
- en-US 纠错提示与解析器一致（`select`/`answer`）。
- MSSW 文档与契约测试同步统一协议。
- 受理预检保留 Run 与待答中断身份；写事务复核同一条 Run、同一道题，预检后出现的新题一律不消费。
- WebChat/MSSWWEB 详情投影与消息准入共用同一个"有效等待"口径（`WAITING` 且未过期）。
- 业务拒绝已确定但回执入队失败：不 ACK，把"只欠回执"写进去重标记；重投只补回执，不重跑业务。
- 终态等待复用提交后唤醒，提示到达即复核；配置预算只是上限。
- 记忆确认到期扫描按会话批量发布唤醒，不在逐行循环里发网络请求。
- 解析器精确标签/选项 id 优先于 `答`/`answer` 命令前缀。

### Checklist

- [x] 旧 Run 预检后终态：补取材料后按新消息受理，`mypy` 无 `_AdmissionMaterials | None`
- [x] 终态等待使用 `run_finalization_wait_ms` 全预算；`admission_stage_slow` 不再把等待算进 write
- [x] 等待终态后出现的新 Run 一律 `RUN_BUSY`；WeCom 不会跨 Run 答题
- [x] WebChat 有效卡片阻止发送/上传并提示；过期卡片恢复发送/上传
- [x] 回执入队失败保持去重占位并告警，平台重投不重跑原消息
- [x] 普通文本不再查询 Worker 待答；`/v1/human-routing` 及其调用链移除
- [x] 记忆确认到期提交后发布追尾唤醒
- [x] 旧卡拒绝使用旧卡实际 outcome，不再固定 `ANSWERED`
- [x] en-US 纠错提示使用英文命令，解析器接受英文别名
- [x] MSSW 文档/契约测试覆盖结构化回答，不再接受 `selection` 答题
- [x] 预检后的新 Run / 新题（含记忆候选 A→B）不能被先前消息消费
- [x] 过期卡片不再拦截 WebChat/MSSWWEB 普通消息；详情投影与准入同口径
- [x] 回执入队失败不丢：去重标记持久化待补回执，重投只补发不重跑业务
- [x] 终态提交后唤醒立即结束等待（测试断言远小于预算）
- [x] 到期扫描按会话批量唤醒；`Answer ...` 标签命中标签而非自由输入
- [x] 更新/新增测试覆盖各条修复

### Spec Delta

```json
[]
```

### Log

- [2026-12-05] created
- [2026-12-05] implemented admission fact binding, single-run expiry finalization, staged-upload resume, verdict-first receipts, state-change waiters, projection fixes
- [2026-12-05T09:10:55.005Z] started tests=5cdc65d7d331
- [2026-12-05] second review: admission identity binding, effective waiting card, durable pending receipt, wake-based finalization, batched expiry wake, parser label precedence
- [2026-12-05T09:56:03.449Z] reopen: second deep-review fixes

### Verification

- 尚未执行
- 2026-12-05T09:26:42.276Z PASS commands=1/1 executed=1 deduped=0 elapsed=146098ms tests=e677bbd085ec head=dc71d593e706 dirty=1 tests-changed
  - review-fixes PASS exit=0
- 2026-12-05T09:59:02.552Z PASS commands=1/1 executed=1 deduped=0 elapsed=176840ms tests=b2271ce16377 head=dc71d593e706 dirty=1 tests-changed
  - review-fixes PASS exit=0

## TASK-009: 第二轮 review 修复：受理事实、过期收尾与唤醒边界

- **Status**: done
- **Depends**: TASK-008
- **Source**: 2026-12-05 第二轮深度 review（受理无题后的记忆候选、过期 Run/附件、回执双失败、唤醒窗口、候选投影）
- **Scenarios**: E-04, E-05, B-02, S-05
- **Spec-Refs**: api/harness-api, im/harness-im, frontend/harness-frontend, memory/harness-memory, persistence/harness-data, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/event_tail_hub.py, apps/agent-runtime/src/muad_agent_runtime/application/run_deadline.py, apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/infrastructure/dedupe.py, tests/agent_runtime/test_runs_api.py, tests/agent_runtime/test_run_finalization_wait.py, tests/agent_runtime/test_capacity_webchat_shared_tail.py, tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py, tests/agent_runtime/test_human_input_resolution_context.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/agent_runtime/test_memory_redesign_supervisor.py, tests/gateway/test_inbound.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "review-2",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_runs_api.py", "tests/agent_runtime/test_run_finalization_wait.py", "tests/agent_runtime/test_capacity_webchat_shared_tail.py", "tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py", "tests/agent_runtime/test_human_input_resolution_context.py", "tests/agent_runtime/test_human_question_single_delivery.py", "tests/agent_runtime/test_memory_redesign_supervisor.py", "tests/gateway/test_inbound.py"],
    "timeout": 900,
    "parallel": false
  }
]
```

### Description

第二轮 review 的合入阻塞项：受理时没有题却消费后来出现的记忆候选、过期 Run/过期卡片后的普通消息与上传、回执入队和待补标记同时失败仍 ACK、终态唤醒的登记窗口与非状态事件放大查询。另收口候选投影（标签编号误削、从旧工具结果推断题型）。

### Checklist

- [x] 受理时是否有题作为显式事实带进写事务；HUMAN_INPUT 与 MEMORY_CONFIRMATION 统一复核
- [x] Run 期限已过且无有效卡片时，按已有 Run 到期收尾后作为新消息受理
- [x] resume 路径解析并落库暂存上传，与新建路径同事务/同回滚
- [x] 业务拒绝先持久化结论再尝试回执；in-flight 占位不再证明业务结论，不许 ACK
- [x] 受理等待先登记 waiter 再读状态；只有状态变化提示唤醒受理等待者
- [x] `1.1 版本` 不被当作编号；ask_user 无候选时保持自由文本，不回退历史 customer_options
- [x] 新增/更新测试覆盖以上各条

### Spec Delta

```json
[]
```

### Log

- [2026-12-05] created
- [2026-12-05T10:04:39.885Z] started tests=a2ca93b9ffe3

### Verification

- 尚未执行
- 2026-12-05T10:17:54.968Z PASS commands=1/1 executed=1 deduped=0 elapsed=71833ms tests=33db0341e5ee head=0e926fe2e6f6 dirty=1 tests-changed
  - review-2 PASS exit=0

## TASK-010: 第三轮 review 修复：回执恢复、上传归属、终态唤醒与 Skill 准入

- **Status**: done
- **Depends**: TASK-009
- **Scenarios**: E-04, E-05, B-02, S-05
- **Spec-Refs**: api/harness-api, im/harness-im, artifact/harness-skill, persistence/harness-data, test/harness-test, worker/harness-worker
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/api/runs.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/immutable_store.py, apps/agent-runtime/src/muad_agent_runtime/application/attachments/inbound.py, apps/agent-runtime/src/muad_agent_runtime/application/human_input_parser.py, apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/run_submission.py, apps/console-platform/backend/src/muad_console_platform/application/resolve_service.py, apps/console-platform/backend/src/muad_console_platform/application/skill_artifact_validation.py, apps/console-platform/backend/src/muad_console_platform/application/skill_draft_service.py, apps/console-platform/backend/src/muad_console_platform/application/skill_review_service.py, apps/console-platform/backend/src/muad_console_platform/application/skill_service.py, apps/console-platform/backend/src/muad_console_platform/cli.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/repositories/skill_repository.py, apps/console-platform/backend/src/muad_console_platform/infrastructure/skill_validator.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/inbound_streams.py, apps/im-gateway/src/muad_im_gateway/infrastructure/dedupe.py, build/INTRANET-K8S-DEPLOY.md, deploy/k8s/README.md, docs/operations/bff-agent-integration.md, packages/api-kit/src/muad_api/errors.py
- **E2E**:
- **Skip-Tests**: false
- **Skip-Reason**:

### Tests

```json
[
  {
    "id": "review-3",
    "argv": ["uv", "run", "python", "-m", "pytest", "-q", "tests/agent_runtime/test_archive_tools.py", "tests/agent_runtime/test_async_background_semantics.py", "tests/agent_runtime/test_async_skill_preflight.py", "tests/agent_runtime/test_capacity_webchat_admission_create.py", "tests/agent_runtime/test_capacity_webchat_public_projection.py", "tests/agent_runtime/test_capacity_webchat_queue_projection.py", "tests/agent_runtime/test_capacity_webchat_reply_generations.py", "tests/agent_runtime/test_capacity_webchat_retry_policy_freeze.py", "tests/agent_runtime/test_capacity_webchat_run_controls.py", "tests/agent_runtime/test_capacity_webchat_runtime_slots.py", "tests/agent_runtime/test_capacity_webchat_shared_tail.py", "tests/agent_runtime/test_capacity_webchat_upload_runtime_api.py", "tests/agent_runtime/test_capacity_webchat_upload_staging.py", "tests/agent_runtime/test_context_protection.py", "tests/agent_runtime/test_human_input_parser.py", "tests/agent_runtime/test_human_input_resolution_context.py", "tests/agent_runtime/test_human_question_single_delivery.py", "tests/agent_runtime/test_memory_redesign_confirmation.py", "tests/agent_runtime/test_memory_redesign_supervisor.py", "tests/agent_runtime/test_memory_tools.py", "tests/agent_runtime/test_message_delivery.py", "tests/agent_runtime/test_run_finalization_wait.py", "tests/agent_runtime/test_runs_api.py", "tests/agent_runtime/test_skill_argv.py", "tests/agent_runtime/test_skill_operation_identity.py", "tests/agent_runtime/test_skill_tools.py", "tests/agent_runtime/test_task_pending_human_answer.py", "tests/agent_runtime/test_webchat_human_binding.py", "tests/agent_worker/test_delivery_messages.py", "tests/agent_worker/test_scheduled_v2_delivery.py", "tests/agent_worker/test_scheduled_v2_human.py", "tests/architecture/test_channel_neutrality.py", "tests/console_skill/test_import_api.py", "tests/console_skill/test_javascript_package.py", "tests/console_skill/test_resolve_skills.py", "tests/console_skill/test_skill_api.py", "tests/console_skill/test_skill_repository.py", "tests/console_skill/test_validator_boundaries.py", "tests/contracts/test_capacity_webchat_chat_contracts.py", "tests/contracts/test_capacity_webchat_event_contracts.py", "tests/frontend/test_capacity_webchat_composer_uploads.py", "tests/frontend/test_capacity_webchat_reply_stream_state.py", "tests/frontend/test_capacity_webchat_run_actions_ui.py", "tests/frontend/test_capacity_webchat_webchat_services.py", "tests/gateway/test_capacity_webchat_gateway_admission.py", "tests/gateway/test_capacity_webchat_gateway_sse.py", "tests/gateway/test_capacity_webchat_webchat_resource_api.py", "tests/gateway/test_channel_contracts.py", "tests/gateway/test_dedupe.py", "tests/gateway/test_delivery_api.py", "tests/gateway/test_execution_progress.py", "tests/gateway/test_human_input_error_render.py", "tests/gateway/test_human_question_delivery_filter.py", "tests/gateway/test_inbound.py", "tests/gateway/test_inbound_concurrency.py", "tests/gateway/test_inbound_stream_retention.py", "tests/gateway/test_run_busy_activity_copy.py", "tests/gateway/test_scheduled_v2_wecom_flow.py", "tests/gateway/test_stream_renderer.py", "tests/im_connector/test_outbound_frame_pacing.py", "tests/migrations/test_context_history_index.py", "tests/skills/test_self_skill_creator_guidance.py", "tests/test_error_catalog.py", "tests/test_memory_contracts.py", "tests/test_memory_taxonomy.py"],
    "timeout": 900,
    "parallel": false
  }
]
```

### Description

复查并修复已复现的拒绝回执恢复、跨网页入口上传核属与取消回滚、首读期间终态唤醒、候选标签内容、存量 Skill 准入和投递键切换。

### Checklist

- [x] 终态提示和普通流事件的查询预算有回归覆盖
- [x] 网页续跑按当前入口核属上传，取消可复用原上传重试
- [x] 回执在短时写入或读取故障后可恢复，未知状态不 ACK
- [x] 候选标签保持业务原文，编号由投影生成
- [x] 可执行 Skill 的生效和目录排除缺少有效契约的版本
- [x] Worker 切换发布步骤核对未决旧投递

### Spec Delta

```json
[
  {
    "id": "DELTA-001",
    "op": "add",
    "target": "im/harness-im",
    "rule": "有持久出站能力的入口，可终结拒绝由 Runtime 按原提交身份持久化并重放。Gateway 只在回执交付链受理后确认拒绝消息；未决占位、读不到去重状态、待补回执均保留待处理，死信也须先持久化再确认。",
    "evidence": "✅ 以同一消息键取回原拒绝，恢复投递后补发回执。❌ 根据占位确认入站，或因占位仍在而耗尽受理重试预算。"
  },
  {
    "id": "DELTA-002",
    "op": "add",
    "target": "im/harness-im",
    "rule": "普通消息中的暂存上传以本次受信入口、租户和用户为核属依据，创建和续跑采用同一套发布与事务回滚规则。终态等待在读取状态前登记并保留已到达提示，只有状态变化才唤醒受理等待者。候选原文随题目冻结，展示序号由投影生成。",
    "evidence": "✅ Web 面跨入口续聊按当前入口校验上传，取消后可重试，流增量不触发状态读。❌ 用旧 Run 的入口核属新附件，或改写候选标签。"
  },
  {
    "id": "DELTA-003",
    "op": "add",
    "target": "artifact/harness-skill",
    "rule": "生效版本在导入或审批时验证调用契约。存量版本发版前重验并记录版本校验结果，目录和执行材料只读取通过验证的版本，修复时按不可变制品流程导入新版本。",
    "evidence": "✅ 发布前按租户复验，目录查询消费校验状态，纯指令包保持有效。❌ 在受理热路径反复读取 Skill 归档，或让缺契约的可执行旧版本留在目录中。"
  }
]
```

### Log

- [2026-12-05] created
- [2026-12-05T11:42:31.751Z] started tests=91f07a45e10a

### Verification

- 尚未执行
- 2026-12-05T12:00:16.586Z FAIL commands=0/1 executed=1 deduped=0 elapsed=213920ms tests=c4f984df7f55 head=bbb59caa3f6d dirty=1 tests-changed
  - review-3 FAIL exit=1
- 2026-12-05T12:55:50.873Z FAIL commands=0/1 executed=1 deduped=0 elapsed=227440ms tests=c4f984df7f55 head=1376adc5132f dirty=0 tests-changed
  - review-3 FAIL exit=1
- 2026-12-05T12:59:58.015Z PASS commands=1/1 executed=1 deduped=0 elapsed=222554ms tests=c4f984df7f55 head=1376adc5132f dirty=0 tests-changed
  - review-3 PASS exit=0
