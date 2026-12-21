# 定时任务预览与执行一致性 · 后端设计

2026-12-13 · 待评审 · [PRD v0.3](schedule-draft-preview-ux.prd.md) · [生产证据](schedule-draft-preview-ux.production-review.md) · [人工验收](schedule-draft-preview-ux.scenarios.md)

## 1. 执行边界与数据流

草稿 Run 提交的 2990 字 Prompt 与本次 Task 输入相同。详情展示取错字段，执行端另有平台接入缺口。修复分布在三个边界，调度、确认和投递各沿用现有事务。

| 边界 | 权威数据 | 输出 |
|---|---|---|
| 创建与确认 | Worker 校验后的 Draft、来源、目标和预检 | Runtime 预览和确认回执，模型业务说明 |
| 触发与执行 | 修订模板、计划时刻、冻结快照、本次工具结果 | 当次输入、业务结论、当前尝试的产物 |
| 查阅 | 修订、Execution、事件、发件箱和渠道结果 | Console 详情与历史、管理员导出 |

## 2. 草稿与回执 · FEAT-01/02/03

### 2.1 投递决策表

用户的选择作用于单个计划的后续执行。模型只提交业务意图和可选的可信目标标签。入口仅用于新建时推导默认值及发送本轮交互消息。不得把 session_target 当作结果去向。

| 操作 | delivery 输入 | 决策 | 异常 |
|---|---|---|---|
| CREATE、promote_run | 省略 | 优先受信出站来源，其次按现有顺序选绑定 IM，无绑定则 NONE | 绑定查询异常和确实无绑定分开记录。无法确定推送时只展示可证明的实际配置 |
| UPDATE | 省略 | 按 base_schedule_id + base_config_version 继承原修订的完整投递计划 | 找不到修订、版本过期或原目标失效时不自动替换 |
| 任意 | {"intent":"NONE"} | 显式关闭，清空目标，跳过绑定查询 | 同时传 target 或 route 直接拒绝，不能靠忽略冲突通过 |
| 任意 | {"intent":"PUSH","target":"可信标签"} | 在当前用户获准目标中唯一匹配 | 不可用、同名歧义或越权均不能降级到默认目标 |
| 新建或从 NONE 恢复 | {"intent":"PUSH"} | 当前可出站来源优先，否则按新建绑定规则选择。预览明确将启用的目标 | 无目标时提示绑定或改为仅保留，禁止静默改成 NONE |
| 原 PUSH 更新 | {"intent":"PUSH"} 无目标 | 沿用原目标。明确换目标须选择可信目标 | 失效时要求重新指定或关闭 |

省略和显式关闭必须在请求指纹中可区分。显式 null、空对象和未知枚举不等同省略。NONE 不保留“上一个收件人”，恢复推送时不从历史记录猜测目标。若用户要求“只在异常时推送”等当前不支持的条件，先澄清，不把它压成无条件 PUSH 或 NONE。

### 2.2 从工具入参到修订的唯一解析路径

1. Runtime 的 _draft_schedule_update 已经读取目标详情，但 _draft 只把 arguments 传入 _authoring，导致 _delivery 按当前入口重新选路。将 kind 和原 delivery_intent 传入编译上下文。对表中继承分支，在 _plan 构造 SchedulePlan 时省略 delivery 参数，利用 Pydantic model_fields_set 区分未提供字段，禁止读取默认 NONE 作为用户选择。_draft_body 同样省略该键。无需向模型或 ScheduleDetail 暴露原 route。CREATE 和 promote 显式写出解析结果。
2. Worker parse_draft_request 展平 plan 后保留字段存在性，禁止先完整 model_dump 再解析。API 的原请求 fingerprint 和 Runtime _draft_key 基于实际提交体，保留省略与 NONE 的区别。重放已受理命令先返回原响应，不能按新绑定重算。
3. ScheduleDraftService.create 在 _update_target 后、预检前核对 tenant、owner、agent、schedule、current_revision_id 和 config_version。仅 UPDATE 且 delivery 未显式设置时，从原修订读取 intent 和 delivery_route_id。NONE 不查旧路由。PUSH 按同租户、同 owner、未删除、ACTIVE 查原路由并校验授权，解析 route_json 为 DeliveryRouteInput。原路由失效时仍允许显式关闭或换目标。复用 DeliveryPlan 校验后再构造完整请求，随后预检、生成 payload_json、draft_hash、diff 和 preview_json。持久化后不再存在“继承中”的状态。
4. Runtime _draft_receipt 当前同时返回本地 resolved_plan 和 Worker preview。将 delivery 事实统一取自 Worker preview，移除回执内重复且含原始 route 的 resolved_plan.delivery，保留安全 destination 与业务 payload。同步检查回执消费者及 fixture。ScheduleDraftConfirmResponse 和 confirm_response 增加同形 destination，由确认的修订生成。模型不再从入口反推结果位置。
5. 更新比较除 delivery_intent 外，还要识别 PUSH 到另一 PUSH 的变化。草稿时用既有 compute_route_hash 与原路由身份比较，确认事务中用已校验的 delivery_route_id 与 previous.delivery_route_id 比较。两处采用同一规范身份。diff 仅携带安全前后描述和是否改变，不输出哈希、外部 ID。两个标签相同也须显示“推送目标已更换”，缺乏可区分的可信目标时先澄清。目标变化计入 execution_affecting，不能当作只改名。
6. 确认事务沿用 _locked_schedule 和 _check_cas。确认前复核目标仍可用，upsert_delivery_route 命中历史行不代表授权有效。目标已变、撤销或版本冲突则整体回滚，要求生成新预览。变更确认后旧修订未开始的排队执行按 _cancel_old_revision_work 处理。已经启动的执行及已入队消息仍按原冻结目标处理。关闭推送不会撤回它们，也不删除其他计划共用的路由。

### 2.3 投递边界和回归断言

- 创建草稿的预览、确认、拒绝继续走原对话。只有定时执行结果受 NONE 控制。后台指令只描述交付物，不嵌入“发到当前会话”或另行调用发送工具。关闭平台推送不等于禁用任意业务脚本自带的外部写操作，已明确包含独立发送要求时应先消除冲突。
- terminal_tasks 先尝试带附件的 enqueue_task_message_outbox，未写入且非 no_change 时进入 _enqueue_push_delivery。两条路径都经 scheduled_push_route_id 检查当次修订。NONE 下断言 task.message_outbox、结果 PUSH 类型 task.task_delivery 和关联 runtime.message_delivery 均无新增，结果与附件仍按既有保留策略可查。覆盖成功、失败、受阻、无变化及父任务聚合。
- 纯文本 task_delivery 的 SENT 映射渠道已确认，PENDING、FAILED 保持原义，CANCELLED 显示已取消，不能误标为主动关闭。附件路径另用消息级回执。若发送记录和冻结 NONE 矛盾，展示真实发送事实及异常提示，不以配置抹掉实际发送。仅已明确转交且没有最终回执时显示未知。
- 增补 test_schedule_authoring、test_scheduled_v2_intent_tools、drafts、confirm、delivery 的参数化用例。分别断言工具提交体是否带键、草稿与修订是否一致、两类投递记录和历史显示。并发两份预览分别在不同授权会话提交，同一 base 版本最多成功一次。重放首次确认不得新建修订或重新解析路由。

### 2.4 展示与确认职责

修改 task_tools 对新建、更新和提升任务的工具说明。平时无需主动询问渠道，用户明确要求关闭或恢复时须传入对应选择。只改时间时省略 delivery。保留 test_schedule_intent_golden 对 resolved_plan.payload 的验证，补充回执不含原始 route 的断言。见 B-04、B-05、E-04。

1. 在共享 scheduling.SchedulePreview 和 Worker build_preview 增加 effective_name、结构化 recurrence 和安全 destination。复用 ScheduleJob 的 recurrence 类型。名称提取复用 schedule_confirm 的默认命名逻辑，UPDATE 未改名使用原名称。聊天确认禁止隐式改名。显式改名须重新展示后确认。
2. destination 使用对象 {kind, channel, label}。kind 为 CURRENT_IM、BOUND_IM、OTHER 或 NONE。channel、label 可空。Worker 依据已解析的投递计划和受信来源判定，同租户、渠道、机器人、会话或单聊身份均匹配才用 CURRENT_IM。WebChat 不能命中该分支。绑定关系可证时用 BOUND_IM。只有安全名称才填 label，缺失时显示渠道或“已配置的推送目标”。NONE 表示仅任务中心。ScheduleDetail 从对应修订返回同形对象，脱离来源上下文时用独立可读的目标名称。确认回执使用已生效配置。禁止拼接 external ID。
3. 清理旧 when 和原始 push_target_label 的展示依赖，逐一检查 DTO 构造、重放与消费者。preview_json 是持久数据。发布前盘点有效 pending，如需补齐，按原冻结载荷及可验证来源显式迁移派生字段，无法证明目标时要求重新预览。不改 payload、hash 或历史消息，不用当前绑定重解释旧目标。过期和终态记录只读保留，确认读取路径避免为校验状态反序列化无关旧展示对象。
4. Runtime schedule_draft_events 仅取名称、状态、时间、目标和安全差异。ONCE 单行显示计划本地时间、时区与次数，CRON 另列首次触发和工作日策略。UPDATE 白名单为名称、计划、工作日和目标，业务要求变化提示“执行内容已调整”，其余影响执行的变化提示核对配置。固定文案归 config/api-messages.yaml，覆盖中英文。内部 payload、预检、预算、依赖和 diff 不透传到正文。
5. task_tools 的工具说明、_next_step 和确认/拒绝回执共同约束模型。根据完整任务说明交付物、筛选及窗口，不重复平台状态和口令，不提消息位置或操作老草稿。检查 run_service 的逐字重复替代路径，移除再次要求确认的兜底文案。保留正常终态收尾与混合工具结果。模型说明失败时已发布预览仍可见，失败按原流程披露。两段顺序无要求。
6. 预览以原 Run、Draft、hash 去重。发布失败不能返回成功发布提示。确认只处理上一轮最近可授权预览，出站以用户动作前同目标送达事实为准。迟到、竞争、过期或 ONCE 已过时明确提示重新生成，禁止回退、补跑或自行修改时间。预检、确认复检均不执行业务。

## 3. 平台访问与失败事实 · FEAT-04

- 在 worker/agentic_executor._run_agentic 已有 task_egress 生命周期内将平台执行依赖传给 execute_agentic 和 WorkspaceShellTool。沿用现有 Task 身份、预算与审计，核对 workspace_shell 在计量资源集合的登记。不要再创建第二个出站宿主。
- 按 [Agent Tools 统一包设计 §4.2](../../2026-12-07/agent-tools-package/agent-tools-package.backend.design.md) 实施。工具层唯一入口为 packages/agent-tools/src/muad_agent_tools/shared/execute.py。两端注册同一个定义工厂和分派器。若统一包先落地，直接扩展该实现。若本需求先落地，由 TASK-001 建立该入口并同步切换两端，统一包后续复用。同一变更删除宿主重复的 schema、参数校验和分派分支，不保留旧入口。
- 工厂按宿主提供的可用执行能力生成 schema、描述和目标参数白名单。仅 workspace 且已装配平台能力时声明 platforms。共享 handler 校验非空字符串列表、去空白、去重并拒绝跨目标参数。无平台能力时显式传入 platforms 必须失败，禁止悄悄降成普通 shell。未选平台时保留原有普通 workspace 行为。仅有 workspace 时不声明 Skill，Worker 保留冻结 router 和 tool 选择，draft 仅 Runtime 可用。
- 共享 handler 接收宿主注入的类型化执行函数。优先复用已有类型，确需隔离时才在 ports.py 定义窄接口。入参为受信 call 身份与已校验的命令、工作目录、时限及平台选择，返回脱敏后的执行事实及可见产物引用。工具参数不能提供用户身份、授权结论、会话材料或 broker。共享包不导入 app、平台 SDK 客户端或 I/O 库，不持有跨调用登录态。
- Runtime skill_tools 和 Worker agentic/tools 负责注册与授权绑定。宿主适配器用各自执行身份调用已有 platform-sdk 和 agent-core WorkspaceShellRunner，复用同一套会话与受控出站机制。Run 保留原工作区和配额，Task 保留独立尝试、租约和产物登记。共享的是调用规则，不跨用户、Run 或 Task 传递登录态。
- 显式选择时按 Task 的 tenant、actor、agent 及冻结权限校验平台，执行期取登录态。用同一工具调用身份绑定 host_invocation、登录传输和出站 broker。WorkspaceShellRequest 传 platform_context 和 egress_broker，按需提供 workspace_sessions。保持 task_id、attempt、lease、cwd、deadline、输出校验与登记。沙箱只走现有受控路径。授权、会话、计量或必要依赖不可用时直接返回脱敏结构化错误。
- shared/execute.py 复用 agent-core 的 shell_outcome 构造两端 ToolResult，统一映射脱敏证据、exit_code 和截断信息，保留各宿主可见的输出差异。退出 127 可诊断，通用 shell 不推断业务成败。按共享失败控制处理已知失败、可重试与结果未知，检查点恢复沿用原操作身份。Cookie、CSRF、请求头及登录材料在宿主返回前脱敏。
- 回归分开验证迁移和修复。先比对两端原工具定义、注册顺序及副作用，再记录 Worker 增加受授权 platforms 和结构化退出事实的预期差异。运行 test_agent_tools_boundaries、test_import_direction 和双端行为测试，防止出现第二个定义工厂或把 I/O 引入共享包。

## 4. 业务窗口与取数失败 · FEAT-05/06

| 时间 | 来源与规则 |
|---|---|
| 触发 | 使用 scheduled_at 和修订时区，延迟启动不改变计划日期 |
| 统计 | 固定窗口保留带 offset 的起止时间。相对窗口使用已支持的 fire_date、previous_workday 等变量，以冻结计划槽渲染。日历不可用时显式失败 |
| 接口 | 扩展 TimeToolSet._convert_time 返回 epoch_ms。用带时区瞬间与 UTC epoch 的差值按整数毫秒换算，拒绝无 offset。请求代码从同一对起止变量换算并校验顺序，展示值由同源变量生成 |
| 查询、生成 | 分别记录实际成功取数和实际生成时刻，不用计划时刻填充 |

AGENT_TURN 保留原 DAY 推导用于日期参考。调整 render_scheduled_turn_prompt 的标题，标明计划时刻和参考自然日，明确业务窗口优先。避免默认午夜范围覆盖 09:00 至次日 09:00。SKILL_PLAN 显式窗口保持原义。禁止 authoring 同时手填日期与毫秒。案例应得到 1796950800000 和 1797037200000。已有冲突值不自动替换，识别到歧义时停止查询并要求修订。

### 取数与交付的决策

| 可验证事实 | 处理 |
|---|---|
| 本次业务查询成功且覆盖完整 | 校验分页、窗口、字段及行数后才将最终文件写入本次输出目录。成功返回零条按需求生成空表 |
| 登录失败、业务请求失败或数据不完整 | 在临时目录停止处理，记录 blocked 或 needs_attention 并说明缺口。禁止改用旧表。正文按现有无附件路径投递 |
| 明确获准使用指定历史文件 | 标明来源、时效、缺列及复用范围。模板授权只涵盖版式，不能继承数据 |
| 文件登记失败 | 不宣称文件可下载或已发送，保留失败说明及登记错误 |

在草稿工具说明和 unattended 契约写入上述规则，移除对聊天 deliver_artifact 的承诺。输出目录会自动登记，故中间表和原始响应必须留在输出目录外。正式 Skill 优先使用其业务结果契约。对本次明确的平台能力失败，按共享控制阻断不可继续的调用，阻断时不能再生成替代表。需要继续执行的合法诊断分支保留正文及诊断附件。

**保证边界** 任意 workspace 脚本能读取旧文件。仅靠提示、HTTP 200、退出码或文件时间均无法证明每行来源。对要求强制验证来源的固定报表，建议使用可校验查询结果的正式 Skill，由同一执行代码完成取数、校验和写出。通用 Prompt 采用上述失败控制与行为回归，不新增猜测文件语义的全局拦截器。若验收要求任意脚本都能证明来源，需另行评审受限输入和可信产物生成范围。

## 5. 详情、业务与交付读取 · FEAT-03/06

沿现有 ScheduleDetail、FireItem 和 ExecutionDetail 读接口同步更新 Worker、Console 转发、共享 DTO、前端 services 和测试。保留 instruction 与 payload 原义。历史按执行关联修订读取，模板和当次渲染输入分开。管理员查冻结输入沿用执行导出。无新增业务表。

delivery_summary 统一为 {status, items, intent_mismatch}。items 每项含 target_label（可空）和 status，沿用 TaskArtifactDeliveryRef 的状态词表并支持纯文本 CANCELLED，不对外返回 target_key。汇总额外允许 MIXED、NOT_PUSHED、SUPPRESSED。intent_mismatch 仅在当次冻结 NONE 却存在对应结果发送事实时为 true。PUSH 缺证据且有执行时返回 UNKNOWN 和空列表。文本投递限定 execution_delivery_key 及 PUSH，发送尝试与 Task 的执行尝试分别处理。

- FireItem 和任务详情增加 result_status 与 delivery_summary。前者取当次 result_json.result_status，允许 done、progress、blocked、needs_attention、no_change 或 null。后者包含 status 与按目标的安全状态明细，不传原始路由。无 Execution 的跳过记录两者为 null。沿用原 execution_status 与 artifact_count。
- 复用 schedule_read._execution_run_facts 分页批读和 _artifact_deliveries 的消息状态映射。以租户、任务、最终消息键、目标键关联 task.message_outbox 与 runtime.message_delivery，限定 TASK owner，排除已删除记录。附件按当前尝试及版本关联。父任务代发时按实际发送 owner 关联。无附件走既有文本投递事实，按 execution 读取 task_delivery 对应记录，不能由是否存在文件猜测渠道。
- 同键以 Runtime 消息结果为准。outbox PENDING 或 FAILED 表示尚在排队或转交失败，APPLIED 仅证明转交。没有后续证据则 UNKNOWN。DELIVERING 归入 PENDING。DEGRADED 单列。只有实际 DELIVERED 才显示渠道确认，不能解释为已读。只有明确 NONE 为 NOT_PUSHED。明确静默且无附件为 SUPPRESSED。缺记录为 UNKNOWN。
- 所有预期目标均确认才汇总 DELIVERED。状态不同汇总 MIXED 并保留逐项结果。仅有整条消息回执时不拆造正文或附件回执。no_change 仅抑制正文，blocked 和 needs_attention 不能因有附件丢失正文。保留现有 outbox 稳定键与重试，不重投、不改调度状态。

## 6. 导出与诊断 · FEAT-07

Console execution_export_repository 在原只读快照内补充上述发送事实的最小字段。所有查询参数化并限制租户和执行范围，缺段、截断及不可用状态进入数据质量说明。只读投影共用无数据库依赖的状态映射。禁止导出 route_json、凭据或新引入的原始载荷。

execution_export_view 与 execution_diagnosis 共用一次归一化调用集合。Run 主统计沿用 runtime audit。Task 主统计以根执行的 MODEL_CALL、TOOL_CALL 完成事件为准。按执行与事件 seq 去重，开始事件仅辅助匹配耗时，重试保留独立完成事实。来源 Run、子 Task 与审计副本不加到根计数。过程中的失败读取嵌套 outcome，失败按事件去重，业务需关注单列，不加成一次工具失败。无法确定全量时标注仅统计可见部分。历史缺失 typed exit 不从正文补写。

JSON、Markdown、calls.csv 和 failures.csv 共同消费同一集合。保留执行层 COMPLETED，展示业务需关注及交付未知。已恢复工具失败仍可见。无充分证据时不输出“无失败成功”。同步检查导出 schema、消费方及快照。生产形状 fixture 应计 29 次模型、28 次工具并定位 SCHEMA_INVALID。

## 7. 验证、发布与规范

| 范围 | 自动验证与规范 | 人工 |
|---|---|---|
| FEAT-01/02 | scheduled_v2_drafts、draft_events、confirm、draft_authorization，覆盖重放、乱序、过时、UPDATE、promote_run。worker/harness-worker#RULE-011，im/harness-im#RULE-016 | S-01、S-02、E-01、B-01 |
| FEAT-04/05 | workspace_assembly、workspace_shell_tool、scheduled_agent_turn、time_tools、prompt_unattended_contract。用隔离 PG/Redis、真实沙箱与可控 HTTP 验证请求窗口、越权、计量、无旧表替代、零条、恢复及脱敏。snapshot/harness-snapshot#RULE-005、#RULE-006，secret/harness-secret#RULE-003，time/harness-time#RULE-time-001 | S-03、E-02、B-02 |
| FEAT-03/06/07 | scheduled_v2_read_api、delivery、execution_export_* 及 diagnosis。覆盖多目标、缺回执、延迟、跨租户、截断、统计与旧事实。worker/harness-worker#RULE-007，artifact/harness-skill#RULE-018 | S-03、E-03、B-03 |

按 PRD 顺序在隔离环境验收。发布前校验 pending 兼容性与旧计划清单，契约变更协调发布。异常时成组回退对应服务和前端，保留历史消息、修订、产物和回执。禁止重放已过期的一次性任务。需要修正的计划通过新草稿确认。
