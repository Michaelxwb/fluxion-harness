---
{"version":1,"requirement":"task-reply-language"}
---
# 本次有效回复语言开发任务

依据 [PRD v1.2](task-reply-language.prd.md)、[设计 v0.5](task-reply-language.design.md) 和 [人工验收场景](task-reply-language.scenarios.md)。每次用户提交按 **本次明确要求 → 用户记忆偏好 → 任务创建时冻结的平台默认值** 确定语言。追问答复重新判断，同一提交的重试、重放、工具等待恢复复用已确定的值。

**开发与验证顺序**

| 顺序 | 交付内容 | 重点验证 |
|---|---|---|
| TASK-001 与 TASK-002 可并行 | 语言规则、提交级持久化与内部事件契约 | 设计 §3.2.1 的 36 条用例、隔离、幂等、回滚和公开投影 |
| TASK-003 → TASK-004 | Gateway 读取内部事件，企微在首条流式发送前登记提示 | G-01 至 G-05、W-01 至 W-09 |
| TASK-005 → TASK-006 | 接入模型、追问和系统模板，统一失败收尾 | 首轮及中间轮次的实际请求、四组正文对照、异常恢复和取消竞争 |

**验证口径**　实现时在声明的测试模块补充能检出旧行为的回归。每次只运行对应 TASK 声明的命令，使用项目测试环境及隔离存储。执行时核对收集数和跳过项，分别记录命令、实际结果与未覆盖原因。数据库并发、Redis 窗口和 HTTP 流的集成边界不得用内存替身代替。单函数遵守项目长度和类型约束，异常显式处理，诊断仅记录必要的脱敏关联信息。

**发布与回滚**　先验证 Gateway 对新旧流的兼容性，再发布 Runtime 写入方。无需迁移或回填，回滚保留已写入的内部记录，核对旧版本忽略该事件且不重复投递。原有规范已覆盖本次行为，各项 Spec Delta 均为空。范围不含流式正文过滤、输出改写、IM 换代、Connector 协议、定时任务或页面语言。

**验收边界**　按设计 §4.3，发布前核对 W-01 至 W-09 的自动化证据及 B-03 真实企微录屏和交付结果。其余六个场景在真实 IM 和 WebChat 上逐项记录。模型原话出现异语时保留样本，单独标记体验问题。人工验收结果留在场景文档，全部任务完成后等待功能与代码复核。

**自动化结果**　六项 TASK 的七条声明测试命令均通过。26 个测试模块合并复跑通过 554 项，另有 32 项真实 Redis 窗口测试通过，合计 586 项。测试使用隔离的 PostgreSQL 16、Redis 7 和 Python 3.12。各任务分别运行时有重叠用例。提 PR 前在隔离容器中复跑了其中 148 项 Agent Core 测试，全部通过，未重复计数。

**人工复测**　修复分支构建并部署后，用户反馈本次复测未发现问题。真实客户端分场景证据的范围见[验收记录](task-reply-language.scenarios.md)。代码审查由 GitHub PR 跟进。

**企微窗口自动化核验**　以下采用测试时钟和真实 Redis。T 为首次向渠道尝试发送未收尾帧的时刻，数值为相对 T 的毫秒数。网关侧记录命令顺序，Connector 侧使用录制渠道检查回执、索引和交付。真实客户端延迟和录屏仍待 B-03 核验。

| 场景 | 已验证的结果 |
|---|---|
| W-01 | 模拟排队 650 秒，强制刷新和定时刷新均未发出准备帧。双向切换时，先登记本次语言的提示，再发送同一条消息的首个状态。 |
| W-02 | 登记和首帧确认按两种顺序到达。任一缺失时均无索引，两者齐备后分值为 T + 595000，硬截止为 T + 600000。 |
| W-03 | 首次确认延迟至 T + 2000，起点和截止保持不变。始终未确认时无发送资格。 |
| W-04 | 在 594999、595000、599999、600000 检查。依次为未到期、可用 5000 毫秒、可用 1 毫秒、不可再发。可用时间仅表示领取资格。 |
| W-05 | 登记或确认在 596000 才齐备时只剩 4000 毫秒，在 600000 齐备时不再发送。 |
| W-06 | 运行中和等待工具时允许提示一次。等待用户、取消、已完成、查询失败或失去租约时不补发，保留已展示正文。 |
| W-07 | 旧流缺帧或语言值非法时，在首个有效活动前按入口语言登记。直接终止或等待用户不提前开窗。 |
| W-08 | 登记失败保留正文和终态。拒绝、发送结果未知和回调失效分别核验，未借用其他会话的回调。 |
| W-09 | 语言帧前后断流、重放、同一任务新答复分别验证。重放保留原窗口时间和首次绑定，新答复按自己的消息身份登记。 |

可复查 [Gateway 命令顺序](../../../../../tests/gateway/test_progress_settings.py)、[断流与续答](../../../../../tests/gateway/test_waiting_resume.py) 和 [Connector 窗口记录](../../../../../tests/acceptance/im_gateway/test_connector_primitives.py)。

## TASK-001: 按当前用户输入、记忆偏好与冻结默认值确定语言

- **Status**: done
- **Depends**:
- **Source**: task-reply-language.design.md#321-显式回复指令判定表
- **Scenarios**: S-01, B-01, B-02
- **Spec-Refs**: i18n/harness-i18n, memory/harness-memory, snapshot/harness-snapshot, im/harness-im, test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/memory/language.py, apps/agent-runtime/src/muad_agent_runtime/application/human_input_parser.py, apps/agent-runtime/src/muad_agent_runtime/application/human_input_resolution.py, tests/agent_core/test_memory_language.py, tests/agent_runtime/test_human_input_parser.py, tests/agent_runtime/test_human_input_resolution_context.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"locale-decision","argv":["python","-m","pytest","-q","tests/agent_core/test_memory_language.py","tests/agent_runtime/test_human_input_parser.py","tests/agent_runtime/test_human_input_resolution_context.py"],"timeout":300,"parallel":false}
]
```

### Description

FEAT-01、FEAT-04，设计 §3.2 和 §4.1。Agent Core 提供不访问存储的语言判定。Runtime 只把当前真实用户原文及冻结的候选上下文交给判定函数。先识别独立的肯定要求，未命中时用 `resolve_reply_locale` 在本次有效记忆与任务创建时冻结的默认值间选择。

- **Invariants / Failure cases**: 数字和候选内容原样作答，允许在业务选择后单独指定语言。引文、否定、代码、翻译目标、含混指令、模型或工具文本不得触发切换。缺少可靠来源返回未知。不得读取上一提交的语言。
- **Verification**: 按 L-01 至 L-36 分别断言提取值和生效值。9 行追问样例各以上轮中文和英文复测，核对第三项业务含义、自由输入和多选原文。L-09 取中文偏好，L-33 取冻结英文。
- **Non-goals / Compatibility**: 不新增模型调用，不改原消息、普通作答的准入规则、记忆写入权限或定时任务。沿用已有语言规范化规则。

### Checklist

- [x] 将判定表转为参数化回归，验证正反例、双向覆盖及未知值。
- [x] 验证同一句“用中文回答”在指令、候选、引文中的结果不同，错误实现会被测试检出。

### Spec Delta

```json
[]
```

### Log

- [2026-12-21] 创建，待任务拆解评审。
- [2026-12-21T13:41:45.743Z] started tests=f24e0945a335

### Verification

- `locale-decision` 通过 93 项。覆盖 L-01 至 L-36 和边界判断，追问样例分别带入上轮中文和英文。
- 2026-12-21T13:48:30.428Z PASS commands=1/1 executed=1 deduped=0 elapsed=52142ms tests=f24e0945a335 head=092606a1f2ad dirty=1
  - locale-decision PASS exit=0
## TASK-002: 保存每次提交的语言决定并定义可重放的内部事件

- **Status**: done
- **Depends**:
- **Source**: task-reply-language.design.md#34-数据归属和恢复
- **Scenarios**: S-01, B-01, B-02
- **Spec-Refs**: snapshot/harness-snapshot, api/harness-api, im/harness-im, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/reply_locale.py, apps/agent-runtime/src/muad_agent_runtime/application/run_events.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/public_events.py, tests/agent_runtime/test_run_events.py, tests/agent_runtime/test_event_tail_batching.py, tests/agent_runtime/test_capacity_webchat_history_queries.py, tests/agent_runtime/test_sse.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"locale-event","argv":["python","-m","pytest","-q","tests/agent_runtime/test_run_events.py","tests/agent_runtime/test_event_tail_batching.py","tests/agent_runtime/test_capacity_webchat_history_queries.py","tests/agent_runtime/test_sse.py"],"timeout":300,"parallel":false}
]
```

### Description

FEAT-02、FEAT-04，设计 §3.3.1、§3.4 至 §3.6。在 Runtime 应用层新增 `reply_locale.py`，提供按提交读取和首次保存语言的接口。用同一条 `CanonicalEvent` 保存 `REPLY_LOCALE_RESOLVED`，内部流类型为 `run.reply_locale`，载荷为 `{"reply_locale":"en-US"}` 或对应中文值。本项用测试提交验证接口，实际启动调用在 TASK-005 接入。

- **Invariants / Failure cases**: 校验租户、会话、Run、提交和执行权。遵循现有锁顺序，以稳定的 `source_event_id` 和现有唯一索引防重。竞争读回已提交决定，过期执行者退出，事务失败不发帧。数据库错误不得降级成无语言。未知值不写假记录。
- **Verification**: 用隔离 PostgreSQL 验证并发首次写、事务回滚、执行权变化、同 Run 新提交、跨租户隔离和重启重放。检查 G-03、G-04 的原序号、跳号后分页、历史及公开事件过滤。记录真实 SQL 次数，每个有值的提交只新增一行。
- **Non-goals / Compatibility**: 不变更表、索引或共享快照，无历史回填。旧行可读，回滚保留内部行。内部记录不进入公开流、对话历史和模型上下文。

### Checklist

- [x] 验证两次并发裁决只有一个持久结果，重试不分配新序号，不按 Run 最近值取语言。
- [x] 核对内部追尾与提交重放读到同一载荷，WebChat 历史和流不泄露内部元数据。

### Spec Delta

```json
[]
```

### Log

- [2026-12-21] 创建，待任务拆解评审。
- [2026-12-21T13:41:45.900Z] started tests=c89bc9bd2710

### Verification

- `locale-event` 通过 46 项。使用隔离 PostgreSQL 验证写入竞争、回滚、执行权、跨提交隔离及内部重放。并发首次保存仅插入一条语言记录，单次读取只查一次。公开 WebChat 事件与历史均未出现该记录。
- 2026-12-21T13:49:41.902Z PASS commands=1/1 executed=1 deduped=0 elapsed=70782ms tests=c89bc9bd2710 head=092606a1f2ad dirty=1
  - locale-event PASS exit=0
## TASK-003: 让 Gateway 按当前提交的语言渲染固定提示

- **Status**: done
- **Depends**: TASK-002
- **Source**: task-reply-language.design.md#331-gateway-从哪条事件取值
- **Scenarios**: S-01, S-02, B-01, B-02
- **Spec-Refs**: im/harness-im, i18n/harness-i18n, api/harness-api, test/harness-test
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/sse.py, apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/application/stream_renderer.py, apps/im-gateway/src/muad_im_gateway/application/progress.py, tests/gateway/test_sse_parser.py, tests/gateway/test_runtime_client.py, tests/gateway/test_waiting_resume.py, tests/gateway/test_execution_progress.py, tests/gateway/test_english_reply_policy.py, tests/gateway/test_capacity_webchat_gateway_sse.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"gateway-locale","argv":["python","-m","pytest","-q","tests/gateway/test_sse_parser.py","tests/gateway/test_runtime_client.py","tests/gateway/test_waiting_resume.py","tests/gateway/test_execution_progress.py","tests/gateway/test_english_reply_policy.py","tests/gateway/test_capacity_webchat_gateway_sse.py"],"timeout":300,"parallel":false}
]
```

### Description

FEAT-01、FEAT-02、FEAT-04，设计 §3.3.1、§3.5、§4.2。将 `run.reply_locale` 加入内部事件词表，只从解封后的 `event.data["reply_locale"]` 取值。校验当前 Run 和序号，更新本次 `_RunStreamState` 后推进游标。进度、操作提示和断流文案在渲染时读取该状态。

- **Invariants / Failure cases**: 只接受 `zh-CN` 和 `en-US`。旧流无决定时使用入口回退，非法值留诊断，同提交异值保留首个有效决定并告警。其他 Run 不影响本次状态。同一提交重连保留已处理值和游标，新答复从自身提交起点读取。
- **Verification**: 按 G-01 至 G-04 使用 TASK-002 的真实帧格式，测试分片、语言帧前后断线、无模型回合、同 Run 两次提交与并行租户。断言固定模板语言正确，原始片段顺序及字节、工具调用次数和公开流可见范围不变。窗口登记断言由 TASK-004 完成。
- **Non-goals / Compatibility**: 不从 `run.created`、正文或终态推断语言。语言帧自身不发可见消息，不清空渲染缓冲、修改租户缓存或新增公开事件。旧 Runtime 仍可用。

### Checklist

- [x] 核对重复、乱序、缺字段及错误事件类型，确保不会用错误语言覆盖已保存的结果。
- [x] 定时和强制进度、断流与固定文案回调都用本次目录，重连不重复创建 Run 或投递。

### Spec Delta

```json
[]
```

### Log

- [2026-12-21] 创建，待任务拆解评审。
- [2026-12-21T13:49:42.028Z] started tests=b57f1b20b728

### Verification

- `gateway-locale` 通过 102 项。覆盖内部事件分片、异常值、重放、断流及原始正文保留。已知 WebSocket 依赖产生两条弃用警告。
- 2026-12-21T14:00:40.925Z PASS commands=1/1 executed=1 deduped=0 elapsed=102517ms tests=b57f1b20b728 head=092606a1f2ad dirty=1
  - gateway-locale PASS exit=0
## TASK-004: 在企微首次流式发送前登记本次语言的窗口提示

- **Status**: done
- **Depends**: TASK-003
- **Source**: task-reply-language.design.md#332-企微窗口在首次发送前登记
- **Scenarios**: B-03, S-02
- **Spec-Refs**: im/harness-im, i18n/harness-i18n, test/harness-test
- **Paths**: apps/im-gateway/src/muad_im_gateway/application/inbound.py, apps/im-gateway/src/muad_im_gateway/channels/routed.py, tests/gateway/test_progress_settings.py, tests/gateway/test_execution_progress.py, tests/gateway/test_waiting_resume.py, tests/architecture/test_channel_neutrality.py, tests/gateway/test_capacity_webchat_gateway_sse.py, tests/acceptance/im_gateway/test_connector_primitives.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"window-order","argv":["python","-m","pytest","-q","tests/gateway/test_progress_settings.py","tests/gateway/test_execution_progress.py","tests/gateway/test_waiting_resume.py","tests/architecture/test_channel_neutrality.py","tests/gateway/test_capacity_webchat_gateway_sse.py"],"timeout":300,"parallel":false},
  {"id":"window-redis","argv":["python","-m","pytest","-q","tests/acceptance/im_gateway/test_connector_primitives.py","-k","window or handoff or notice"],"timeout":300,"parallel":false}
]
```

### Description

FEAT-02、FEAT-04，设计 §3.3.2、§4.3。仅对 `has_reply_window` 生效。`run.created` 绑定身份并按原规则计时。有效语言帧到达时先按本次目录生成窗口提示并等待 `BIND_REPLY_WINDOW` 入队返回，再允许首条非终态流式帧入队。旧流按设计列出的首个活动边界回退。

- **Invariants / Failure cases**: 登记前强制刷新和定时刷新都不能提前开窗。首次异步操作前标记登记状态。重放沿用原身份，跨进程不覆盖首次绑定。拒绝、直接终止或等待用户不补发准备提示。入队失败记录诊断，不能阻塞正文和终态。入队、成功绑定、企微确认、终态送达分开断言。
- **Verification**: W-01 至 W-03 覆盖长排队、首次尝试、绑定与确认乱序。W-04 至 W-06 覆盖调度点和硬截止两侧、迟到、终态竞争、撤销、失权和状态未知。W-07 至 W-09 覆盖旧流、失败、重连、续答及单次交付。使用可控时钟和隔离 Redis，新增窗口测试名包含 `window`、`handoff` 或 `notice`，核对选择器实际收集结果。
- **Non-goals / Compatibility**: 企微首条临时进度会延后，任务提交、原执行期限和非窗口渠道不变。继续使用原 Connector 的首次尝试时间、确认与索引规则，不增协议、缓存字段或第二条发送链。

### Checklist

- [x] 断言首次尝试前无窗口起点，登记与首帧确认两者齐备才按原起点建索引。核对开始前排队超过一个窗口的用例。
- [x] 覆盖提前完成、提示已关闭、结果未知、原回调失效。原气泡已展示的正文不变，最终结果使用原交付身份。
- [x] 保留 B-03 真实企微双向语言、首条进度等待时间及原会话结果的发布前核验要求。

### Spec Delta

```json
[]
```

### Log

- [2026-12-21] 创建，待任务拆解评审。
- [2026-12-21T14:00:41.098Z] started tests=e82881abb810

### Verification

- `window-order` 通过 104 项，有两条 WebSocket 依赖弃用警告。`window-redis` 通过 32 项，选择器排除 69 项。首次收集缺少 Console 模块，校正测试容器导入目录后两个命令均通过。详见上方 W-01 至 W-09 记录。
- 2026-12-21T14:07:45.474Z FAIL commands=1/2 executed=2 deduped=0 elapsed=135745ms tests=e82881abb810 head=092606a1f2ad dirty=1
  - window-order PASS exit=0
  - window-redis FAIL exit=4
- 2026-12-21T14:12:50.424Z PASS commands=2/2 executed=2 deduped=0 elapsed=156262ms tests=e82881abb810 head=092606a1f2ad dirty=1
  - window-order PASS exit=0
  - window-redis PASS exit=0
## TASK-005: 在首次模型请求前确定语言并贯穿多轮执行

- **Status**: done
- **Depends**: TASK-001, TASK-002, TASK-004
- **Source**: task-reply-language.design.md#33-一份结果的生命周期
- **Scenarios**: S-01, S-02, B-01, B-02, B-03
- **Spec-Refs**: i18n/harness-i18n, snapshot/harness-snapshot, memory/harness-memory, im/harness-im, api/harness-api, test/harness-test
- **Paths**: packages/agent-core/src/muad_agent_core/agent/runner.py, packages/agent-core/src/muad_agent_core/prompt/builder.py, apps/agent-runtime/src/muad_agent_runtime/application/executor.py, apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/human_question.py, apps/agent-runtime/src/muad_agent_runtime/application/reply_locale.py, tests/agent_core/conftest.py, tests/agent_core/test_runner.py, tests/agent_core/test_prompt_builder.py, tests/agent_runtime/test_runner_executor.py, tests/agent_runtime/test_execution_defaults_settings.py, tests/agent_runtime/test_human_question_single_delivery.py, tests/agent_runtime/test_human_input_resolution_context.py, tests/agent_runtime/test_run_events.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"model-request-locale","argv":["python","-m","pytest","-q","tests/agent_core/test_runner.py","tests/agent_core/test_prompt_builder.py","tests/agent_runtime/test_runner_executor.py","tests/agent_runtime/test_execution_defaults_settings.py","tests/agent_runtime/test_human_question_single_delivery.py","tests/agent_runtime/test_human_input_resolution_context.py","tests/agent_runtime/test_run_events.py"],"timeout":300,"parallel":false}
]
```

### Description

FEAT-01、FEAT-02、FEAT-04，设计 §3.2 至 §3.4、§4.1。复用 `_load_startup_component` 首次注入的同一份记忆，通过中立回调接入 TASK-001 和 TASK-002。先读取或保存决定，再构造模型语言段及追问操作、上下文窗口限制等系统提示。Runtime 按已提交序号输出内部帧。

- **Invariants / Failure cases**: 同一提交只确定一次。首轮、工具返回、等待恢复、压缩和重试不重复追加约束。追问答复从自己的首个请求起重新判断，使用原任务冻结默认值。旧快照无依据时省略语言段，记忆不可用时按可信来源回退，存储故障或丧失执行权时不能用未提交的决定继续。
- **Verification**: 用可记录请求的测试模型核对实际系统消息和语言段数量。覆盖上轮临时中文、本轮只答 `3`，以及中文记忆与明确英文要求冲突。用隔离数据库和 Runtime HTTP/SSE 入口核对语言事件先于本次模型调用和执行提示，交由 Gateway 真实解析器读取。重试、压缩降级和工具恢复不增加语言查询、模型调用或业务副作用。
- **Non-goals / Compatibility**: Agent Core 不依赖 Runtime 存储，不改定时任务或用户记忆。不翻译候选、修改题干或拦截模型输出。压缩失败按现行规范保留原历史。上线顺序为先读端后写端。

### Checklist

- [x] 以真实提交及追问验证平台默认变更只影响新任务，有效记忆与本次输入优先级正确。
- [x] 每个模型请求都覆盖确认语、旁白、追问、结论。故意漏传中间一轮或重复语言段时回归必须失败。
- [x] 验证无模型的已裁决路径、语言帧与首次活动先后、题干单次投递和原工具参数，确认旧流仍能回退。

### Spec Delta

```json
[]
```

### Log

- [2026-12-21] 创建，待任务拆解评审。
- [2026-12-21T14:12:50.643Z] started tests=bd66d89df89a

### Verification

- `model-request-locale` 通过 145 项。首次混跑发现 Agent Core 的 `no_datastore` 标记误作用于 Runtime，现将其限定在本目录。补齐追问的收件人后，首次订阅在 `WAITING_INPUT` 结束，避免一直等待终态。真实 Run 续答与 HTTP 验证确认，原任务冻结英文、首轮临时指定中文、平台中途改中文时，续答 `3` 仍选第三项，模型请求使用英文。模型由可记录请求的测试提供方代替。
- 2026-12-21T14:15:56.210Z FAIL commands=0/1 executed=1 deduped=0 elapsed=103063ms tests=bd66d89df89a head=092606a1f2ad dirty=1
  - model-request-locale FAIL exit=1
- 2026-12-21T14:33:15.017Z FAIL commands=0/1 executed=1 deduped=0 elapsed=300510ms tests=bd66d89df89a head=092606a1f2ad dirty=1
  - model-request-locale TIMEOUT exit=null
- 2026-12-21T14:40:49.565Z PASS commands=1/1 executed=1 deduped=0 elapsed=78286ms tests=bd66d89df89a head=092606a1f2ad dirty=1
  - model-request-locale PASS exit=0
## TASK-006: 消除正文对失败、部分完成及维护收尾语言的影响

- **Status**: done
- **Depends**: TASK-005
- **Source**: task-reply-language.design.md#35-接口与失败矩阵
- **Scenarios**: E-01, E-02, S-01, S-02, B-01, B-02
- **Spec-Refs**: i18n/harness-i18n, arch/harness-arch, snapshot/harness-snapshot, im/harness-im, test/harness-test
- **Paths**: apps/agent-runtime/src/muad_agent_runtime/application/run_service.py, apps/agent-runtime/src/muad_agent_runtime/application/reply_locale.py, apps/agent-runtime/src/muad_agent_runtime/application/finalization/**, tests/agent_runtime/test_finalization_render.py, tests/agent_runtime/test_finalization_funnel.py, tests/agent_runtime/test_run_service.py, tests/agent_runtime/test_run_finalization_wait.py, tests/agent_runtime/test_stream_cancel_midway.py, tests/agent_runtime/test_run_empty_reply.py
- **E2E**:
- **Skip-Tests**:
- **Skip-Reason**:

### Tests

```json
[
  {"id":"finalization-locale","argv":["python","-m","pytest","-q","tests/agent_runtime/test_finalization_render.py","tests/agent_runtime/test_finalization_funnel.py","tests/agent_runtime/test_run_service.py","tests/agent_runtime/test_run_finalization_wait.py","tests/agent_runtime/test_stream_cancel_midway.py","tests/agent_runtime/test_run_empty_reply.py"],"timeout":300,"parallel":false}
]
```

### Description

FEAT-03，设计 §3.3 至 §3.6、§4.1。让 `_failed_final_text`、`_append_pending_failure`、维护、超时和取消路径共用按提交读取语言的逻辑。删除 `disclosure_locale` 的正文统计、导出和依赖旧行为的断言。失败模板和码族说明继续使用 `config/agent-messages.yaml`。

- **Invariants / Failure cases**: 已保存的语言唯一有效。首次裁决前即终止时，按三层顺序使用当时已知的来源，缺失时依照旧快照和目录规则回退。保留真实执行状态、失败原因、已完成部分、用户原文与投递身份。重启、重复收尾和取消竞争不重复追加说明。
- **Verification**: E-01 以空白、英文、截图中文确认语和混合正文分别触发轮次耗尽与请求校验失败，断言英文摘要同时说明停止原因、阻塞项、下一步和完成情况。E-02 核对部分成功、超时、用户停止和维护收尾。补测中文反向、首轮前终止、原始文件名和接口路径、已保存决定与快照冲突及正文不变。
- **Non-goals / Compatibility**: 不改变失败分类、预算、工具重试或投递语义。不硬编码中英文，不修改 API 语言协商，不增加模型调用或重写已输出内容。模型原话偏离要求时另行保留样本。

### Checklist

- [x] 复现旧实现按中文正文错误选取摘要语言的回归，验证四组对照及双向覆盖。
- [x] 验证重启与维护读到正确提交，取消和失败并发只产生合法终态，部分完成内容及补充提示各保留一次。
- [x] 对照 S-01、S-02 单独记录请求约束、固定模板和模型原话。测试结果不能代替真实客户端验收。

### Spec Delta

```json
[]
```

### Log

- [2026-12-21] 创建，待任务拆解评审。
- [2026-12-21T14:40:49.730Z] started tests=521e35b192a0

### Verification

- `finalization-locale` 通过 142 项。E-01 四组输入在轮次耗尽和 `COMMON_VALIDATION_ERROR` 同时出现时保持英文系统摘要，分别核对停止原因、阻塞、下一步及完成情况。E-02 覆盖部分完成、取消竞争、到期维护与重复收尾。实际会话复测反馈见[验收记录](task-reply-language.scenarios.md)。自动化断言不替代模型原话的逐条核对。
- 2026-12-21T14:43:08.117Z PASS commands=1/1 executed=1 deduped=0 elapsed=89708ms tests=521e35b192a0 head=092606a1f2ad dirty=1
  - finalization-locale PASS exit=0
