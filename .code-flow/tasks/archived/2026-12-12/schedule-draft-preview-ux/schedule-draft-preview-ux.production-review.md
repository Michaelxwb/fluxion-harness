# 生产草稿链路核查：上海体育大学一次性导出

分析日期：2026-12-12。仅分析导出包与当前源码，未修改生产任务或业务代码。

本轮讨论的方案方向已调整为保留模型业务说明与 Runtime 配置预览两段式，并精简各自内容；早期 review/PRD 中的“强制一条最终回复”不作为本次核查前提。

2026-12-13：已将本文证据与前述 UX 问题合并到 [PRD v0.3 修复方案](schedule-draft-preview-ux.prd.md)，状态为待评审，尚未修改业务代码。

## 1. 导出包的实际范围

输入目录：`/Users/jahan/Downloads/run-4e51ca37-e0a0-4544-9e01-1908b83a3743-succeeded`。

- Run：`4e51ca37-e0a0-4544-9e01-1908b83a3743`，类型 RUN，状态 COMPLETED / SUCCEEDED。
- 时间：2026-12-12 19:46:03 至 19:46:27（Asia/Shanghai），耗时 24.537 秒。
- 输入：“改成一次行的定时任务吧19:50执行，”。
- 工具调用只有 `current_time` 与 `draft_schedule`；无业务 Task、egress 请求或 Excel 产物。
- 两个 Artifact 分别为历史 transcript 与外置工具结果，不能当作已生成 Excel 的证据。
- 这是 19:46 创建草稿的聊天 Run，不含 19:47 用户确认的后续 Run，也不含 19:50 定时执行。

因此文件名中的 succeeded 表示这次草稿交互成功，不能证明导出任务执行成功或文件已送达。

## 2. 可复核时间线

| canonical seq | 北京时间 | 已发生的事实 |
|---|---|---|
| 386 | 19:46:03 | 收到用户修改请求 |
| 397 | 19:46:14 | current_time 返回 2026-12-12、周六、上一工作日 2026-12-11 |
| 400 | 19:46:24 | 模型提交 draft_schedule：短 instruction 与完整 payload.prompt 分开传入 |
| 402 | 19:46:24 | Runtime 发布草稿预览，带 draft ID、hash 和过期时间 |
| 403 | 19:46:24 | 工具回执记录草稿 PENDING / CREATE；预览已经发布 |
| 411 | 19:46:27 | 模型发布业务说明，并加入过时确认和旧草稿操作的错误提示 |
| 412 | 19:46:27 | 本次 Run 完成 |

关联 Draft：`5b84cd15-40c9-4cbe-b04c-0feb3a2c5072`。

## 3. 详情展示问题已定位，完整 Prompt 在草稿链路中存在

seq 400 的实际工具参数同时包含：

- `instruction`：用户当次原话，即“改成一次行的定时任务吧19:50执行，”。
- `payload.kind`：AGENT_TURN。
- `payload.prompt`：完整执行指令，包含窗口、接口请求、筛选条件、24 列、三个页签和交付要求，共 2990 个字符。
- `recurrence`：ONCE，`2026-12-12T19:50:00+08:00`。

已通过程序断言：seq 402 预览中的“执行内容”与 seq 400 的完整 `payload.prompt` **逐字一致**。因此不是 Runtime 渲染时将 Prompt 截短或换成了用户最后一句话。

源码显示详情 API 同时返回 `instruction=revision.instruction_raw` 与 `payload=revision.payload_json` 的解析结果；Console 详情页只渲染 `detail.instruction`。实际调度准入读取 `payload.prompt`，执行输入读取其冻结后的渲染结果。

结论：截图显示的是“原始请求”，缺失实际执行配置的展示。建议保留原始请求作为辅助信息，自主执行任务另外显示当前修订的完整 `payload.prompt`，支持换行、展开及复制。不要把 instruction 当作完整任务说明，也不要用新摘要覆盖保存的执行配置。

此包尚不能独立证明确认后的生产 Revision 和 19:50 执行输入，因为它们不在导出范围内。

## 4. 错误时间戳已经进入实际草稿入参

Prompt 的自然语言窗口是 2026-12-11 09:00 至 2026-12-12 09:00，但接口参数写的是：

| 入参中的毫秒时间戳 | 实际 Asia/Shanghai 时间 | 所述 2026 年时刻的正确时间戳 |
|---|---|---|
| 1765414800000 | 2025-12-11 09:00 | 1796950800000 |
| 1765501200000 | 2025-12-12 09:00 | 1797037200000 |

current_time 已返回正确年份与工作日日期。错误数值在调用 draft_schedule 前就存在于模型提交的参数中，并被原样展示；不是调度器的时区换算错误，也不是只有聊天复制文本出错。

能确定错误已进入草稿；不能确定执行时是否按错误数值请求接口，或执行模型是否纠正它。原始历史未完整包含在此包中，也不能断言错误最早产生于本轮还是继承自更早对话。

防止复发应让接口时间参数由明确的本地日期、时区经代码换算，避免模型同时手写两套时间表达后互相冲突；不建议为任意自然语言 Prompt 增加正则猜测式的自动修复。

## 5. 模型追加说明越过了平台事实

seq 411 的两项说明不符合当前代码：

1. “确认时已经过了 19:50，平台会把它当作已到点任务处理”：确认创建调用 future_fire_at；ONCE 已无未来触发点时拒绝，返回 SCHEDULE_NO_FUTURE_OCCURRENCE。
2. “回复拒绝把上方旧预览丢掉”：普通确认/拒绝绑定最近展示的预览，不能用这一操作选择更早草稿。

保留两段式时，模型负责业务目标与约束说明；时间生效规则、确认对象和投递去向应依据平台回执，不允许模型自行解释或承诺。以上结论不需要改动确认状态机。

## 6. 证据入口与验证边界

- [原始请求](/Users/jahan/Downloads/run-4e51ca37-e0a0-4544-9e01-1908b83a3743-succeeded/report.json:33)
- [current_time 结果](/Users/jahan/Downloads/run-4e51ca37-e0a0-4544-9e01-1908b83a3743-succeeded/report.json:1467)
- [完整草稿工具入参](/Users/jahan/Downloads/run-4e51ca37-e0a0-4544-9e01-1908b83a3743-succeeded/report.json:1557)
- [Runtime 预览](/Users/jahan/Downloads/run-4e51ca37-e0a0-4544-9e01-1908b83a3743-succeeded/report.json:1639)
- [模型追加说明](/Users/jahan/Downloads/run-4e51ca37-e0a0-4544-9e01-1908b83a3743-succeeded/report.json:1759)
- [Console 展示字段](/Users/jahan/workspace/fluxion-harness/apps/console-platform/frontend/src/modules/task-schedule/ScheduleDetailSideSheet.tsx:189)
- [详情 API 字段来源](/Users/jahan/workspace/fluxion-harness/apps/agent-worker/src/muad_agent_worker/application/schedule_read.py:485)
- [执行输入来源](/Users/jahan/workspace/fluxion-harness/apps/agent-worker/src/muad_agent_worker/scheduler/fire.py:811)

本轮离线断言通过：完整 Prompt 与预览逐字相同、原始请求与 instruction 相同、recurrence 为目标单次时间、工具调用与产物范围、两个时间戳的实际年份。

没有访问 MSSP、执行导出、修改定时任务或读取生产数据库。要核实实际数据窗口、文件内容及送达结果，下一份证据应来自该定时任务 19:50 的调度历史所关联的 Task/Execution 链路，而不是创建草稿的聊天 Run。

## 7. 后台 Task 证据补充

用户随后提供 `task-97947c98-82f8-4ef9-a856-381dddcb2c87-succeeded`。以下结论来自这个后台执行包，补足上一节尚缺的执行事实。

Task 于 2026-12-12 19:50:04 启动、19:53:19 结束，耗时 194.950 秒；关联 Schedule 为 `4a8293eb-67e0-4105-95ab-81ec8ea6cab5`，冻结计划时刻为当日 19:50（Asia/Shanghai）。

### 7.1 完整 Prompt 确实进入后台执行

已断言后台 `execution.input.prompt` 与创建草稿时的完整 `payload.prompt` 逐字相同，均为 2990 字符，包含同一组错误年份的时间戳。

由此可以排除这次任务在保存、确认或调度过程中把完整 Prompt 丢成一句修改请求。Console 显示短指令的问题仍是显示字段选择错误。

### 7.2 本次没有取得新的 MSSP 业务数据

| seq | 实际事件 | 说明 |
|---|---|---|
| 6 | execute 拒绝 `platforms`，返回 SCHEMA_INVALID | 后台工具 schema 不支持聊天端使用的参数 |
| 11 | 去掉 platforms 后运行 session-manager，exit_code=127、command not found | 未获得平台登录态 |
| 26 / 31 | 列出并读取运行前已有 Excel | 旧文件在本次执行前已存在，原主表 1 条、参考表 3 条 |
| 101 | 沙箱内域名解析测试返回 gaierror | 不能据此断言整个生产容器或集群没有外网 |
| 114 / 116 | 读取旧 Excel 的完整记录 | 为后续重新组表提供数据 |
| 119 / 121 | 写脚本，将旧数据重新组成 4 条记录并生成文件 | 没有获得本次接口查询结果 |
| 129 / 131 | 修正 Sheet2 空表提示，重新生成并登记版本 2 | 产物登记成功 |
| 139 / 141 | record_result(status=needs_attention) | 模型明确记录了业务需关注状态 |

本次 28 次工具调用里，所有 execute 均为 workspace；没有执行 Skill 业务查询或 deliver_artifact。最终回复也明确披露未能调用 MSSP 接口、改用旧工作簿数据。因此错误时间戳仍在冻结输入里，但本次没有形成可核验的实时查询结果，不能说已实际查询了 2025 年数据。

### 7.3 根因是后台 workspace 平台能力未接齐

当前代码与现场错误一致：

- Runtime 的 `skill_tools.py::_workspace_shell_with_platforms` 支持选择 platforms，并注入平台上下文和受控出站 broker。
- Worker 的 `agentic/tools.py::_register_execute` 不接受 platforms；其 workspace 分支只接受 target/command/cwd/timeout_sec。
- Worker 的 `agentic/workspace.py::WorkspaceShellTool.execute` 构造 WorkspaceShellRequest 时，没有传 platform_context、workspace_sessions 或 egress_broker。
- 共享 WorkspaceShellRunner 在 platform_context 为空时直接运行普通沙箱，不启用平台登录态与受控出站注入。

因此只重新登录、给 schema 加一个 platforms 字段，或在镜像安装 session-manager 命令都不能完整解决问题。需要把 Worker 接到与聊天端同源的、带授权及审计的执行期平台上下文与受控出站能力，保持沙箱边界。

另一个失败事实丢失点：seq 11 的 content.exit_code=127，但 typed outcome.exit_code=null、business_status=NOT_APPLICABLE，事件外层 status=OK。Worker WorkspaceShellTool 当前只把 exit code 序列化进正文，返回默认 ToolResult outcome；“命令没执行成功”没有成为结构化工具失败事实。

### 7.4 Excel 是旧数据重组，不能作为本次查询验收结果

已对生成脚本做 AST 静态解析，未执行包内代码：

- 新表的 4 个事件 ID 与旧表 4 个事件 ID 完全相同。
- 第一条来自旧主表，已有字段保持一致。
- 另外三条来自旧参考表，处置状态从待处置改为处置中；每条缺少一级类型、优先级、主机名、源IP、资产分组、数据来源、研判结论、GPT研判摘要、事件说明这 9 个明细字段。
- “窗口内事件总数 7”沿用旧表，未经本次查询确认。
- 新表生成时间被写死为 19:50，实际文件生成/登记发生于 19:53；旧表自身的生成时间文字也不是本次实时取数证明。
- 最终回复和 Sheet3 写了数据复用、字段缺失说明，因此不能称其完全隐瞒数据来源；但也不能把旧数据改版当成完成了此次查询要求。

工具记录显示新文件为 `上海体育大学_事件跟踪表_20261212.xlsx`，3 个页签，Sheet1 为表头加 4 条数据、24 列，登记版本 2，大小 9948 字节。导出包没有 Excel 二进制，以上来自生成代码、校验 stdout 和产物登记元数据，未逐单元格打开实际产物验证。

### 7.5 执行完成、业务结论、交付结果应分别判断

- 执行状态是 COMPLETED，表示执行流程结束。
- 业务结论是 needs_attention，保存在 execution.result.result_status，并有 record_result 回执。
- 已证明文件注册为 Task-owned OUTPUT；delivery_status=null，此包没有实际送达回执，不能从“已随消息发出”的模型文案断言企微已收到，也不能断言没有收到。

导出报告还存在口径缺口：summary 写模型调用 0、工具调用 0、失败 0，diagnosis 标记 SUCCEEDED_WITHOUT_FAILURES；事件中实际有 29 个完成的模型调用、28 个工具完成事件，至少包含一次结构化 SCHEMA_INVALID 失败。

源码解释：summary 只计 runtime 审计表，没有从 Worker task_event 还原调用数；Task 诊断仅扫描 FAILED/DELIVERY_FAILED 或顶层 error_code，没有覆盖嵌套工具失败；outcome_for 直接把 COMPLETED 映射为 SUCCEEDED，未表达 needs_attention。不能把这些统计中的 0 当作没有执行、没有失败的证据。

### 7.6 后台证据入口与处理顺序

- [冻结的完整执行输入](/Users/jahan/Downloads/task-97947c98-82f8-4ef9-a856-381dddcb2c87-succeeded/report.json:34)
- [最终结果及 needs_attention](/Users/jahan/Downloads/task-97947c98-82f8-4ef9-a856-381dddcb2c87-succeeded/report.json:57)
- [平台参数被拒绝](/Users/jahan/Downloads/task-97947c98-82f8-4ef9-a856-381dddcb2c87-succeeded/report.json:1317)
- [session-manager 不存在](/Users/jahan/Downloads/task-97947c98-82f8-4ef9-a856-381dddcb2c87-succeeded/report.json:1479)
- [旧数据重组脚本](/Users/jahan/Downloads/task-97947c98-82f8-4ef9-a856-381dddcb2c87-succeeded/report.json:4952)
- [产物登记回执](/Users/jahan/Downloads/task-97947c98-82f8-4ef9-a856-381dddcb2c87-succeeded/report.json:5501)
- [Worker 工具参数契约](/Users/jahan/workspace/fluxion-harness/apps/agent-worker/src/muad_agent_worker/application/agentic/tools.py:462)
- [Worker workspace 调用](/Users/jahan/workspace/fluxion-harness/apps/agent-worker/src/muad_agent_worker/application/agentic/workspace.py:64)
- [聊天端平台执行路径](/Users/jahan/workspace/fluxion-harness/apps/agent-runtime/src/muad_agent_runtime/application/skill_tools.py:787)

优先修复后台平台执行能力和结构化失败表达，再验证真实查询、正确时间窗口及文件交付。详情页展示与草稿文案精简仍需修，但单独完成这些 UX 修改不能修复这次后台执行问题。业务拿不到要求的数据时应明确报告阻塞；未经用户授权，不以旧数据重组代替新的查询交付。

本轮离线断言已验证：Prompt 同一性、首次平台参数失败、命令退出码与 outcome 不一致、旧数据事件 ID 一致性、三条记录各缺九字段、needs_attention、产物版本与大小、缺少送达证据以及报告计数矛盾。未更改生产环境，未重跑业务请求。
