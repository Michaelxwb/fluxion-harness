# Agent Tools 需求与设计复核

2026-12-12 · 评审建议 · 对照 main 的 `932223bc`，原文提交 `c746d967`

[PRD](agent-tools-package.prd.md) · [后端设计](agent-tools-package.backend.design.md) · [原始基线](agent-tools-package.baseline.md)

> 范围承接（2026-12-23）：附件读取工具（`read_attachment`/`view_image`）部分已由 [agent-run-effectiveness · A09](../../2026-12-23/agent-run-effectiveness/agent-run-effectiveness.prd.md) 承接；本文其余内容仍作为本需求复核记录。

**本期统一优化明确改善体验的部分。** 可能影响后续执行、交付或已有用法的部分按 [PRD 体验清单](agent-tools-package.prd.md#体验优化与单独对齐) 逐项对齐。

下文的 Runtime、Worker 分别指 `apps/agent-runtime/src/muad_agent_runtime`、`apps/agent-worker/src/muad_agent_worker`。代码路径相对这两个目录，包路径相对对应 Python 模块。

## 用户体验影响清单

**优先处理漏执行、误报成功和漏交付。** 用户体验以原有合法操作能否完成、结果是否准确、需不需要额外操作衡量。下面是对 `932223bc` 的评估。表中的目标行为和验收点尚待实现或验证。

“复现”表示用本地构造输入调用现有函数或注册表，未向企微发消息。“集成”表示已跑过的隔离库测试覆盖当前行为。“源码”表示已定位分支，用户侧影响仍需场景验证。各项改进应覆盖所有受影响入口，同时保留授权与执行范围。

### 直接影响用户的结果与操作

| 优先级与场景 | 现有表现与证据 | 目标与验收边界 |
|---|---|---|
| 01 高 · 企微机器人失效 | 集成。文本和附件投递遇到部分路由错误会把活动计划置为待处理，后续可能不再执行。普通网络重试耗尽本身并非都触发停调 | 按已确认要求，当次发送失败可查，后续照常执行和尝试投递。演练连续两次失败、第三次恢复，仅送第三次结果。不得改投其他会话，也不自动恢复此前已停的计划 |
| 02 高 · 报表受阻却显示完成 | 复现。对同一份“缺少数据源授权”，blocked、needs_attention、progress 和 done 的普通文本通知都以“后台任务已完成”开头。Worker 查询摘要只返回执行状态。源码显示任务中心按 COMPLETED 展示成功样式 | 推送、详情和企微追问都能区分“有进展”“已完成”“被阻塞”“需要处理”。保留执行终态；缺少授权时给出原因和可执行的下一步，不要求用户从完成提示中猜测是否成功 |
| 03 高 · 系统自动暂停后收不到下次报告 | 源码。当前业务结论 needs_attention 本身未联动暂停。原设计拟新增自动暂停，会改变未来执行次数 | 告知原因和下一步，自动暂停单独对齐。blocked、投递失败、旧版本迟到均不能触发。一次性计划不得复活，企微仍能查询、修改、暂停、恢复 |
| 04 高 · 文件到了，原因没到 | 复现。普通单产物消息分支会返回空文字。多附件发件箱有正文就保留，未生成正文时为空。两条路径不应笼统判为相同故障 | 有异常且有交付件时，用户能同时收到原因和文件。正文为空时用已知结论给出下一步，不能虚构具体原因。正常的纯文件交付继续可用。验证两条路径不漏发、不重复 |
| 05 高 · “无变化”时文件消失 | 集成。现状为 no_change 静默正文，有交付文件仍发送。若把原 PRD 的“不推送”扩大到文件，用户会少收到原有文件 | 保留文件交付，扩大静默范围须单独对齐。分别验证 PUSH 有文件、无文件与 NONE，不改变后续投递意图 |
| 06 中 · 查询昨天的失败任务 | 复现与源码。聊天按 status/page 查询，Worker 只取最近有限条数，无法直接翻页或筛选状态。失败记录靠后时，定时汇总可能漏项 | 两端支持按状态翻页。以超过一页、跨页存在同时间戳的任务验证无重无漏。聊天保留结果与文件线索，Worker 仅见本租户、创建者和 Agent 的有界摘要 |

### 通过模型选工具和执行过程影响结果

| 优先级与场景 | 现有表现与证据 | 目标与验收边界 |
|---|---|---|
| 07 高 · 明确只授权查列表或查详情 | 复现。只配置 list_tasks 或 get_task 任一项，Worker 都注册并允许两项。修复后，依赖额外能力的旧计划可能无法再联查 | 按名称独立授权，缺少能力时说明限制。发布前盘点显式单项配置，不自动扩大授权。验证默认、通配、单项、双项和无授权配置。保留正常聊天中的管理动作 |
| 08 中 · 创建时选了能力，运行时却用不了 | 复现。编写端接受 PLATFORM:pause_schedule 和 PLATFORM:cancel_task，定时 Worker 没有对应的管理工具。仅提供 workspace 的构造场景仍会声明 skill，调用才报 SKILL_NOT_EFFECTIVE | 编写、预览、提示和注册表对可用能力保持一致。无效配置应在提交前指出，不为对齐而开放后台写权限。旧配置需评估影响，避免升级后整批计划失效 |
| 09 中 · 同一技能聊天找得到，定时任务找不到 | 复现。名称“日报”、描述“统计订单”、平台“销售”。用“订单”或“销售 日报”搜索，Runtime 各命中 1 项，Worker 各命中 0 项。精确名称两端均命中 | 统一在各自已授权目录内按名称、描述、平台及多词匹配，限制返回预算并提示截断。保留空查询和精确匹配，不把未授权技能带入结果 |
| 10 中 · 限时执行可能等得更久 | 复现与源码。给 Worker Skill 传不同的 timeout_sec，除参数指纹外，执行器收到相同输入。同步执行使用任务剩余期限。Workspace 已支持超时 | 说明实际生效的时限，提前中止或拒绝原可提交的请求须单独对齐。验证未指定时不变，不延长总期限或重复提交。保留多工具选择、草稿与 workspace 能力 |
| 11 中 · 图片读取和大文件续读 | 复现。对同一图片误用文本读取，Runtime 返回查看引导，Worker 抛出类型错误。共享分页函数对超长首行允许突破预算，测试中 24 KiB 预算返回 73,729 字节。是否导致实际回答截断尚未实测 | 图片应能转到查看工具，避免重复误读。保留文档抽取与文件核属。两端已按行分页，超长行处理需保证可继续、无漏字或重复、无死循环，不能简单截断后跳行 |

### 尚未证实的回归风险

- `record_result` 在每次执行入口新建。需验证记录结论后异步挂起再恢复时，是否会误回落到 done。只验证恢复事实，不能通过重复执行工具找回状态。
- 工具移动后验证存量计划、聊天追问、草稿确认、已生成文件补发、记忆和异步续接。冻结身份、操作幂等、授权范围及性能均要复测。没有证据表明这些正常流程当前已经失效。

### 证据范围

- 定时结果与投递依据 Worker 的 `delivery/messages.py`、`application/task_message_outbox.py`、`application/terminal_tasks.py`、`application/agentic/turn_result.py`，以及 `tests/agent_worker` 下的 `test_scheduled_v2_delivery.py`、`test_task_message_outbox.py` 和 `test_scheduled_agent_turn.py`。展示依据 Console 的 `TaskStatusIcons.tsx` 和 WebChat 的 `task-center/labels.tsx`。
- 工具行为依据 Runtime 的 `application/schedule_authoring.py`、`application/task_tools.py`、`application/skill_tools.py`，Worker 的 `application/agentic/tools.py`、`application/agentic/task_query.py`、`worker/agentic_skills.py`，以及 `muad_skill_sdk.skill_resources.line_page`。复现使用合成任务、模拟查询与执行端口、临时文本文件，未执行实际业务脚本。
- 本地库按租户只读核对。关联有效当前版本且有下次触发时间的活跃计划有 4 个 Skill 和 3 个提醒，没有活跃 Agentic 样本。现有本地数据不足以证明正式环境没有受影响的计划。此前 132 项通过验证的是改造前行为，不能作为修复验收结果。

## 一、重建需求基线

| 原假设 | 当前证据 | 修订建议 |
|---|---|---|
| 等待导出需求建包 | 两端 `pyproject.toml` 已声明依赖。包内已有 `ports.py`、`runtime/exports.py`，Runtime 的 `application/executor.py::_register_export_tools` 按交付路由、目录、草稿、导出客户端和 Skill 条件装配执行记录与 Skill 包导出。已有 `tests/architecture/test_agent_tools_boundaries.py` | 删除建包前置工作，保留两种导出和既有端口的回归。Worker 仍需接入 |
| 十个同名工具各有一套实现 | 两端均调用 `muad_agent_core.time_tools.TimeToolSet`。定时 Worker 不注册 `ask_user`。两端生产装配的内置名称交集最多九个，其中八个仍有独立定义路径 | 按可达场景计算目录。直接复用时间工具，沿用时钟、时区和工作日历注入 |
| Worker 缺少资源分页，统一为 `offset_bytes` | Runtime `application/skill_tools.py`、Worker `application/agentic/tools.py` 和 `worker/agentic_skills.py` 已用 `offset_line/limit_lines`，共用 `line_page`，返回 `next_offset_line`，页内仍有字节上限。与 `artifact/harness-skill#RULE-015` 一致 | 删除补分页需求。保留行游标、截断、二进制拒绝和资源索引。Runtime 独有 `search_skill_resource`，Worker 独有 `list_outputs`，两者补入基线 |
| Worker 的 execute 只支持 Skill | Worker `application/agentic/tools.py::_register_execute` 支持 skill、workspace。Runtime `application/skill_tools.py::_execute_targets` 按可用能力裁剪 skill、workspace、draft | 用每个 target 的字段和执行约束描述能力，废弃设计 §4.2 的宿主级 `timeout_sec` 开关 |
| 有附件时正文可能丢失 | 成功且有交付产物时，Worker `application/task_message_outbox.py` 从当次终态结果同时生成 text 和 attachments。普通文本走另一条路径 | 把验收重点改成两条路径的文案一致、缺正文处理、去重和路由冻结 |

## 二、统一包应解决哪些重复

**包内负责模型契约、通用参数校验、结果构造与分派。宿主保留装配顺序、授权、冻结快照、事务、锁、外部 I/O 和挂起落库。** 沿用现有导出工具的依赖方向，优先复用现成函数和窄接口。无需预先建立全部端口或统一注册器。共享内核不能反向依赖工具包。

| 工具 | 需要保留的差异与处理 |
|---|---|
| `execute` | Runtime 的 workspace 可传 `platforms`，draft 有 `reset_data`，ASYNC Skill 拒绝调用级超时。Worker 的 Skill 由 `SkillExecutionRouter` 解析冻结 key、tool、授权与 schema。workspace 实际使用超时，Skill 分支允许该键但未向 `skills.call` 传递超时。仅提供 workspace 时 Worker 仍声明两个 target 和 `SKILL_EXECUTE`。修正声明和超时语义需另审，纯搬迁先锁定现状。保留写资源身份、重试安全性、子任务和挂起端口同一实例 |
| `load_skill`、`search_skills`、`read_skill_resource` | 复用索引、分页和边界校验。Runtime 的 manifest 包含入口等额外信息，Worker 只给 key/name。路径与分页的校验先后、错误文本也有差异。对“无效路径同时带非法分页”做双端测试 |
| `read_attachment`、`view_image` | Runtime `application/attachments/tools.py` 先核属，图片误读返回引导文本，支持文档抽取与缓存。Worker 通过 `muad_agent_core.tools.attachments.AttachmentReadTools` 先校验窗口，按租户和执行读取，图片误读抛 `ToolError`。复用游标和分段逻辑，保留核属、抽取与缓存边界。成功与失败会影响重试，统一前需显式决定 |
| `list_tasks`、`get_task` | Runtime `application/task_tools.py` 走 Worker HTTP，按租户、用户查询，列表用 status/page 和 items，详情可含 result。Worker `application/agentic/task_query.py` 额外限定 Agent、排除软删，只给有界摘要，列表用 limit 和 tasks，详情有 FOUND/NOT_FOUND。共享分页输入可沿用已定 status/page/page_size，须同步修改查询、排序、分页响应和错误语义。显式投影字段，禁止把完整结果、输入或快照带进 Worker 摘要 |
| 宿主专有工具 | Runtime 的导出、草稿、归档、任务管理、记忆和聊天提问保留各自门控。Worker 的 `list_outputs` 只列本次任务可交付产物，`record_result` 只记录结论。中间 `TOOL_RESULT` 与当前尝试的 `OUTPUT` 分开。MCP 仍按冻结目录装配 |

### 已复现的授权偏差

Runtime `application/schedule_authoring.py::_platform_tool_entry` 允许独立选择两个查询工具。Worker `application/agentic/tools.py::build_registry` 用 `any(...)` 把二者合成一个开关，随后 `_register_task_query` 同时注册并写入 allowed。用现有 `test_schedule_tool_policy.py` 的冻结输入和假查询端口得到下表。

| 显式 tools_allow | 实际出现在 registry 和 allowed 的任务查询工具 | 建议 |
|---|---|---|
| 仅 `PLATFORM:list_tasks` | list_tasks、get_task | 仅 list_tasks |
| 仅 `PLATFORM:get_task` | list_tasks、get_task | 仅 get_task |

这是注册范围扩大，未证明跨租户读取。建议在宿主按名称分别门控，单独审查目录差异，覆盖空策略、通配、单项、双项、无授权和无查询端口。另查编写端允许的 `cancel_task` 等名称，当前 Worker 没有对应工具。不要因共享定义自动开放写能力。

## 三、后台人工交互与企微异常处理统一延期

两者合并登记为[后台任务人工交互与企微异常处理](../../2026-12-12/wecom-background-task-interaction/wecom-background-task-interaction.prd.md)。本期保持后台缺参处理、提问、等待、回答、续跑和数据现状。

保留定时任务创建、查询、修改、暂停、恢复、取消、删除和结果获取。恢复调度（`resume_schedule`）与回答后继续某次执行（`answer_task`）相互独立。投递失败不影响后续执行的规则仍在本期。

## 四、定时结果和企微通知

1. **确定目的地**。Runtime `application/schedule_authoring.py` 已优先采用来源出站会话。WebChat 默认取排序后的首个有效出站目标。当前 `muad_contracts.enums.OUTBOUND_CHANNELS` 仅含 WECOM，多绑定时选的是企微目标。定时执行只读冻结 Revision 的 PUSH 路由，无目标或显式 NONE 不发送。建议保留此规则，创建预览时明确目标，禁止发送时猜测或换绑。
2. **区分执行和业务结论**。Worker `application/agentic/turn_result.py` 支持 no_change、progress、done、blocked、needs_attention。`run.py` 在满足成功条件且未记录时默认 done，无正文也无产物仍会失败。`worker/agentic_executor.py` 将结论写入 result，`application/terminal_tasks.py` 保存最近有意义的结果。执行态仍可为 COMPLETED。建议在现有查询与详情中单列结论，为缺省 done 加日志与指标。记录器每次执行入口重建，需验证先记录再异步挂起、恢复后未重复记录时结论是否保留。
3. **区分两条交付路径**。成功且有 OUTPUT 优先写 TaskMessageOutbox，取本次事务刚写入的结果。无附件、失败、取消等按条件走 TaskDelivery。两者沿用已冻结目标和稳定键。建议共用结论文案生成逻辑，提供 blocked、needs_attention 的原因和下一步。当前工具只收 status，原因来自最终正文，缺失时提供可执行的通用提示，不能编造原因。不要只改 `delivery/messages.py`，也不要另发第二条推送。
4. **暂停规则**。`blocked` 不暂停。`needs_attention` 的业务提示与暂停决策分开。未经单独确认，不新增基于业务结论的暂停行为。保留准入校验和用户操作，覆盖旧版本迟到、已暂停、取消、结束和删除的计划。
5. **投递失败处理（用户已确认）**。投递失败只影响当次发送。重试耗尽或目标不可用时，记录失败原因，结束本次投递，不改变执行结论、投递意图或后续调度。下次按计划正常执行，对当次应推送的新结果重新尝试，不补发旧结果，不切换到未授权目标。现有 Worker 的 `delivery/service.py`、`delivery/message_outbox.py` 在特定路由错误时会暂停计划，后续实现需同步调整两条路径与对应测试。验收覆盖连续投递失败后计划仍正常触发、目标恢复后只收到新结果。
6. **静默范围**。`delivery_intent` 是计划版本的投递意图（PUSH 或 NONE），`no_change` 是定时 Agent 通过 `record_result` 记录的单次业务结论，保存在 `result_json.result_status`。`muad_agent_core.prompt.unattended`、工具描述以及 `test_no_change_suppresses_text_but_delivers_attachments` 都明确只静默正文，有附件仍交付。保留文件交付，`NONE` 仍不主动投递。

## 五、建议的评审顺序与验收依据

1. 先审授权范围和当前工具矩阵。以最终送模的 `registry.model_tools()` 为准，覆盖聊天有无提交身份、草稿确认与拒绝、导出门控、定时工具策略、workspace 单独可用和 MCP 混排。校验顺序、模型名、schema、描述、effect、capabilities、重试、外置、并发、资源与写入键。回调以实际参数比较结果。
2. 工具搬迁按组验收。单独锁定每个宿主的合法与非法调用、取消、事务、事件、产物与 checkpoint 恢复。统一分页和失败语义另列允许差异。性能按后端设计 §7.3 同条件重复对比，逐项排查差异。任何可归因的性能下降均阻断验收。
3. 回归现有交互行为，验证企微查询、暂停、恢复计划后可再次触发，以及草稿确认、聊天提问和异步恢复。定时结果变更最后验收，覆盖有无附件、PUSH/NONE、路由失效、旧版本迟到、已结束单次计划及企微查询、补发、恢复。

## 六、验证范围

- 首轮无数据库模式下，架构、内核挂起、无人值守提示、计划编写、时间、导出和选定 Skill 用例合计 124 项通过。
- PostgreSQL 和 Redis 启动后，使用项目的隔离数据库与 Redis 测试夹具，13 个测试文件共 132 项通过。包含此前单跑的 5 项，覆盖 Worker 工具策略、定时回合、产物清单、消息发件箱、投递与企微路由、查询、表结构一致性、后台问答及竞态、Runtime 回答与聊天挂起。验证的是现有行为。
- 规范复核时单独执行 `test_agent_tools_boundaries.py`、`test_time_tools.py` 和 `test_schedule_tool_policy.py`，16 项通过，验证当前实现的依赖边界、时间工具和定时工具策略。
- 本轮没有验证其他环境的存量、真实企微、浏览器或性能基准。应用代码和已接受规范未改动。
