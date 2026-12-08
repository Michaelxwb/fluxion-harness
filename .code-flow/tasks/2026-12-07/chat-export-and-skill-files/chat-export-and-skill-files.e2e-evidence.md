# 聊天导出与 Skill 文件分离 · 浏览器 E2E 证据

日期：2026-12-08  
执行方式：kimi-webbridge 控制本地 Chrome，真实浏览器 + 本地 dev 服务（Console 8000 / Gateway 8003 / Runtime 8001 / Worker 8002 / 前端 5173）。  
聊天面：Fluxion WebChat entry `2ebfbf9b-d7fd-46e9-be91-a867c4fb5494`，平台用户 Jahan（`3d1a4df0-7fba-482e-bcd9-8a619ef30eb2`），Agent demo01（`f069722a-3752-4316-9613-d1e4e606393c`）。  
Skill：`execution-export` 1.0.0，`user_scope=SELECTED`，已 grant Jahan，已绑定 demo01。self skills 当前仍为 0.1.5。

## 结果总览

| 场景 | 结果 | 说明 |
|---|---|---|
| S-01 导出最近失败 Run | PASS（文件/正文） | 一个 zip，正文说明范围；修复后预算内导出完整，历史截断包见 B-01 |
| S-02 按 Task Execution ID 导出 | PASS | `execution.kind=TASK`，attempt/事件可见；该 Task 无来源 Run |
| S-03 导出当前可用 Skill 包 | PASS | weather-query 1.0.3，zip 与本地构建字节一致 |
| S-04 导出自己的 Skill 草稿 | PASS（基础） | draft id/revision 正确，文件齐全；该草稿无二进制 |
| S-05 Skill 过程文件不进入交付 | PASS（草稿级） | DATA 有 state.json，OUTPUT 只有 result.json；正式 Skill 未单独复跑 |
| E-01 未授权用户看不到工具 | 未执行 | 需要第二个平台用户且绑定同一 Agent |
| E-02 没有终态 Run 时要求 Run ID | PASS | 工具返回 `EXPORT_TARGET_REQUIRED`，Agent 请用户提供 ID，不导出当前 Run |
| E-03 只有成功 Run 时要求失败导出 | PASS（工具行为） | 未误导出成功 Run，未生成文件；Agent 文案把失败归因于当前 Run，措辞需优化 |
| E-04 跨租户目标按不存在处理 | PASS | 返回不存在，无文件，无跨租户内容 |
| E-05 交付未确认不自动重发 | 未执行 | 需要 Gateway 故障注入；单元测试覆盖 |
| B-01 截断的导出包 | PASS（修复后） | 预算内不再任意裁剪；超过 `max_events` 时头部/工具/报告一致，省略数精确；见修复验证 |
| B-02 同一 Run 内重复导出不重复发文件 | PASS（修复后） | 同一 Run 并发两次返回同一 artifact_id，第二次 `deduplicated=true`，只发一个文件 |
| B-03 草稿里的二进制文件不丢失 | 未执行 | 当前测试草稿无二进制 |
| B-04 self-skill-review 接受 DATA 写入 | 未执行 | Console 中 self-skill-review 仍 0.1.5，未绑定 demo01 |
| B-05 输出目录过程文件自检失败 | 未执行 | self-skill-creator 仍 0.1.5，未绑定 demo01 |

## 详细证据

### S-01 / B-01 截断声明不一致

- 对话：`7d23aa33-2ba8-4c9c-97c8-6e5c6cda1271`
- 目标 Run：`acc5bead-68a4-4e28-82b9-c19c87a4b48f`（`FAILED`，`RUN_NO_PROGRESS`）
- 导出 Run：`47ebd3f0-33ed-4c10-a934-2415e34f2b3b`
- artifact：`bb11e04f-b25b-42d2-ac8e-dce61f0e8eed`
- 文件名：`run-acc5bead-68a4-4e28-82b9-c19c87a4b48f-failed.zip`（68,284 bytes）
- 工具结果（seq 77）：
  - `truncated=false`
  - `complete=true`
  - `event_count=65`
  - `delivery=DELIVERED`
- HTTP 响应头：`X-Export-Truncated=false`，`X-Export-Complete=true`，`X-Export-Event-Count=65`
- zip 内 `report.json`：
  - `truncation={"truncated": true, "omitted_events": 25}`
  - `data_quality={"complete": false, "db_complete": true, "export_truncated": true, ...}`
  - `timeline` 实际 40 条
- Agent 正文声称“完整未截断”。

根因（Console）：

- `execution_export_render.py` 的 `_mark_truncated()` / 时间线裁剪发生在渲染阶段，修改的是渲染副本；
- `execution_export_service.py` 返回 `ExportedExecution` 时读取的是渲染前的 `report`，因此 `truncated`/`complete`/`event_count` 与最终 zip 内的报告不一致。

影响：B-01 和 S-01 的“如实说明截断/完整性”验收不通过；用户会拿到实际缺失事件但被正文告知完整的包。

修复后：

- 事件预算只认 `ExecutionExportSettings.max_events`，`fit_report` 不再按 `len/2` 任意裁剪；`max_bytes` 只做最后兜底。
- `truncated`/`complete`/`event_count`/`omitted_events`/`total_events` 从最终渲染结果计算，头部与包内 `report.json` 一致。
- 集成测试：120 条事件、`max_events=40` 时头部为 `40/80/120`，`truncated=true`、`complete=false`；默认预算下 120 条完整导出。
- 当前 dev 库该 Run 已因保留策略只剩 6 条事件；修复后重新调用接口返回 `6/0/6`、`truncated=false`、`complete=true`，不再无故裁剪。

### S-02 Task 导出

- 对话：`7d23aa33-2ba8-4c9c-97c8-6e5c6cda1271`
- Task execution：`4ebb54c0-7016-4c7e-870c-0d71df33acac`（`COMPLETED`）
- 文件名：`task-4ebb54c0-7016-4c7e-870c-0d71df33acac-succeeded.zip`（4,707 bytes）
- `report.json`：`execution.kind=TASK`，`status=COMPLETED`，`outcome=SUCCEEDED`，3 个时间线事件，`tasks[0].attempt=1/max_attempts=5`。
- 该 Task 的 `source_run_id=null`，因此“来源 Run 上下文可见”不适用；另有带 `source_run_id` 的 Task 可用于补充。

### S-03 Skill 包字节一致

- 请求：`把这个 Skill 的包导给我：weather-query`
- 文件：`weather-query-1.0.3.zip`（4,081 bytes）
- SHA256：`eaa60ee041baaf15e1c168e9f1c5c710da3d799ac83e6890591d586cbbb3a3a1`
- 与本地 `skills/weather-query.zip` 的 SHA256 完全一致；未经过文本读取/转写。

### S-04 草稿导出

- 请求：`导出我的 weather-query 草稿。`
- 文件：`draft-a9be09c1-4793-4190-a2da-55c12627004c-r8.zip`（4,081 bytes）
- 内容：`SKILL.md`、`muad.skill.json`、`scripts/main.py`
- 文件名包含 draft id 和 revision 8；草稿测试 data 未进入包（符合当前 archive 边界）。该草稿不含二进制文件。

### S-05 草稿级验证

- 对话：`2830ecaf-752e-4cd2-a138-e51ae8376f6f`，Run `6b39d13a-1c75-4866-8856-206f98d86712`（COMPLETED）
- 测试草稿：`e2e-datasep-20261208`，draft_id `c48e6615-21bc-4f75-a0b0-284915987ba1`，revision 4。
- 脚本执行：`exit_code=0`，stdout `{"ok":true}`，stderr 空。
- DATA 目录：`e2e-datasep-20261208/state.json`（286 B）。
- OUTPUT 目录：只有 `result.json`（192 B），无状态/缓存/临时文件。
- 边界：本次验证的是草稿 `execute(target=draft)`；正式 Skill 未单独复跑，任务文档记录 `asset-discovery` 平台草稿已单独验收。

### E-02 无终态 Run

- 新会话：`9f9ad017-c4f9-4b4e-842a-4786476c9a2b`
- 请求：`导出刚才那次运行记录。`
- 工具结果：`EXPORT_TARGET_REQUIRED`；没有生成文件。
- Agent 请用户提供 Run ID/任务 ID；Run 进入 `WAITING_INPUT`。

### E-03 只有成功 Run

- 对话：`e254cb75-4734-4a47-8edb-1ecc22664352`
- 当时唯一终态 Run 为 `COMPLETED`（`uat-fail-retryable` 执行后 Agent 恢复完成）。
- 请求：`把最近一次失败的运行导给我。`
- 工具返回 `EXPORT_TARGET_REQUIRED`，没有生成文件，没有把成功 Run 当失败导出。
- 文案问题：Agent 说失败发生在“本次正在进行的 Run”，没有明确说明上一终态 Run 是成功；不影响工具结果，但建议优化 prompt。

### E-04 跨租户

- 请求：导出 `test-other-tenant` 的 Task `4b9eb164-4c75-4908-9fef-8c2cb6fc2bb6`
- 结果：目标不存在/不可见，没有文件，没有跨租户内容；导出 Run `69751f2b-34fd-48f6-a257-3ccbdcb6d24b` 以 `FAILED` 收尾（宿主收尾，符合“不补发模型调用”语义）。

### B-02 同一 Run 重复导出

- 对话：`7d23aa33-2ba8-4c9c-97c8-6e5c6cda1271`
- Run：`65446a12-234e-4c5d-a960-387e847b19c9`（COMPLETED）
- 模型在同一回复中连续调用两次 `export_execution_record`，目标 Run 都是 `acc5bead-68a4-4e28-82b9-c19c87a4b48f`。
- 结果：
  - artifact `f1b99a44-d076-47a5-b73e-8a43a33e1939`，`deduplicated=false`
  - artifact `4dcb428d-7408-4d6f-bb28-e0a692976938`，`deduplicated=false`
  - 两个 artifact 的 `metadata.relative_path` 均为 `exports/run/acc5bead-68a4-4e28-82b9-c19c87a4b48f.zip`，size 均 68,284 bytes，均已交付。
- 根因有两层：
  1. `find_registered`（先查）与 `save`（后写）非原子；并发调用都查到空结果。
  2. 更关键的是 Console 每次渲染都会写入不同的 `generated_at`/ZIP 时间戳，同一逻辑导出每次 checksum 都不同；按 checksum 去重永远不可能命中。
- 修复后浏览器复跑（13:38）：
  - 两次调用返回同一个 artifact `a3b3ad5e-c502-4bc0-8e20-5a366478f9e6`；
  - 第 1 次 `deduplicated=false`，第 2 次 `deduplicated=true`；
  - 会话中只新增一个附件。
- 最终方案：`ArtifactWritePort.find(relative_path, source)` 在调用 Console 前按**逻辑路径 + source** 查当前 Run 的 artifact；命中直接交付并按 artifact manifest（truncated/complete/event_count/omitted/total）返回，不重渲染、不重写；未命中才导出并 save。文件系统事实仍由 artifact checksum 承载，但不再作为去重键。
- Review 收口后的浏览器复跑（14:30）：两次调用返回同一 artifact `b6e703a6-5ab6-4b5e-b0f1-89179ec1ab6e`，第 2 次 `deduplicated=true`；第一次新建后第二次命中 manifest，不再调用 Console。

## 修复验证

- `8440ff3c`：截断标志/事件数从最终渲染结果计算（B-01 第一层）。
- `5b514aea`：移除任意 50% 时间线裁剪；事件预算只认 `max_events`，增加 omitted/total；`ArtifactWritePort.find_or_create` 端口级 singleflight（B-01 第二层 + B-02 第一层）。
- `e5cdde81`：去重键改为逻辑路径，不再依赖会随渲染时间变化的 checksum（B-02 第一版）。
- `ba38804e`：Claude review 收口——manifest 预查、60s 请求级 timeout、draft_id metadata 解析、TASK 截断计数、count 降级指标、trace、参数契约、source 隔离；TASK-007 finish 112 passed + mypy 0 error。
- 测试：TASK-003 finish 23 passed；TASK-004 finish 19 passed；TASK-007 review-remediation 112 passed；`uv run mypy apps packages` 0 error。
- 浏览器 B-02 复跑通过；B-01 的正常预算内导出通过，超预算截断由集成测试覆盖（dev 库旧 Run 事件已被保留策略清理，无法再用原 65 事件复现）。

## 未执行项的原因

- **E-01**：当前 Agent 只有 Jahan 一个平台用户，需要第二个用户绑定同一 Agent 且不 grant，才能验证“看不到工具”。
- **B-04 / B-05**：Console 中 `self-skill-creator` / `self-skill-review` 仍为 0.1.5（本地已升 0.1.6 并重新打包），且未绑定 demo01；需要先导入/绑定 0.1.6 才能验证审查器和自检。
- **B-03**：现有可导出草稿不含二进制；需要构造含 PNG/zip 的草稿。
- **E-05**：需要 Gateway/Connector 故障注入；当前只有单元测试覆盖，未做真实故障注入。

## 企业微信实测（2026-12-08）

环境：本地企微客户端“fluxion测试 BOT”，平台用户 Jahan（外部身份 XuWenBin），Agent demo01；WeCom conversation `9db38e41-07e2-4b06-b613-cf22ef8fa613`。通过 macOS UI 自动化发送消息并检查企微文件卡片。

| 场景 | 结果 | 证据 |
|---|---|---|
| S-01 导出失败 Run | PASS | 文件 `run-5dcfac3c-d63f-4642-ad0a-b6ee3cfca154-failed.zip`，12,277 bytes，4 事件，`total=4/omitted=0`，`DELIVERED` |
| S-02 Task 导出 | PASS | 文件 `task-4ebb54c0-7016-4c7e-870c-0d71df33acac-succeeded.zip`，4,708 bytes，3 事件，`DELIVERED` |
| S-03 Skill 包导出 | PASS | 文件 `weather-query-1.0.3.zip`，4,081 bytes，checksum `eaa60ee041baaf15...`，与本地构建一致 |
| S-04 key 路径导出草稿 | PASS | 文件 `draft-a9be09c1-4793-4190-a2da-55c12627004c-r8.zip`，4,081 bytes，checksum 同上 |
| S-04 draft_id 路径导出草稿 | PASS | 同一 artifact，metadata `draft_id=a9be...`，revision 8，`DELIVERED` |
| B-01 截断导出 | PASS | 独立会话构造 10,001 事件失败 Run，显式 ID 导出；企微回复 `truncated=true`、`complete=false`、包内 10,000、省略 1、373 KB、`DELIVERED`；seed 数据已清理 |
| B-02 同 Run 重复导出 | PASS | 同一次回复两次调用返回同一 artifact `001cbe35-e8d3-41ef-84ae-0271cac9112d`，`deduplicated=false` → `true`，企微只新增一个文件 |

未执行：E-01/E-02/E-03/E-04/E-05、B-03、B-04、B-05、S-05 正式 Skill 复跑；E-01 需要第二个平台用户，B-04/B-05 需要把 self-skill-review/creator 0.1.6 导入企微 Agent。

## E-01 其他平台用户未授权验证（WebChat，2026-12-08）

前置：`execution-export` Skill 为 `user_scope=SELECTED`，仅 Jahan（`3d1a4df0-...`）持有 `skill_user_grant`；创建第二个平台用户 `e2e-no-grant-a7ec9e10`（显示名 E2E NoGrant），仅授予 demo01 Agent 访问权，不授予 `execution-export`。

步骤与结果：

1. 该用户通过 WebChat token 交换成功，entries 中 demo01 `allowed=true`。
2. 第一轮发“导出最近的运行记录”，Agent 用 `ask_user` 追问数据源。
3. 回复“本助手历史会话/执行记录，直接导出最近一次失败的 Run，调用 export_execution_record”，同一 Run 恢复并完成。
4. Agent 回复：当前可用工具里没有 `export_execution_record`，不会伪造记录；只执行了 `list_tasks` / `list_schedules` / `search_skills` / `execute`，没有任何导出调用。
5. DB 证据：Run `1f7f7ef9-3ebe-47c2-adf4-43c174cf9c4f` 状态 COMPLETED；`runtime_snapshot.skill_catalog_json` 不含 `execution-export`；`tool_call_audit` 无 `export_execution_record`；`artifact` 0 条；回复无附件。

结论：PASS。未授权用户既看不到也调不到执行导出工具，不能拿到其他用户的执行记录。测试用户、会话、Run 与 token 已在验证后清理。

跨租户场景（E-04）按用户要求本轮不验证。

## 同租户其他用户 Run 的授权导出（企微手工，2026-12-08）

操作：Jahan 在企微对话中手工导出 Jahan02 的 Run `f7dd0b23-ce88-4d40-9de3-5881881843ef`（Jahan02 仅绑定 demo01，无 `execution-export` grant）。

结果：PASS（数据准确，包完整）。

- 文件 `run-f7dd0b23-ce88-4d40-9de3-5881881843ef-succeeded.zip`，12,038 bytes，sha256 `3e1e89f7...`，与 DB artifact `c2bfb6ca-...` 的 size/checksum 一致。
- 包内 7 个文件：`report.json`、`report.md`、`events.csv`、`failures.csv`、`calls.csv`、`tasks.csv`、`README.md`。
- 与 DB 逐项核对一致：Run ID / trace / COMPLETED / 起止时间；10 条非 delta 事件（14 条 `ASSISTANT_DELTA` 按设计排除）；2 次模型调用（1603ms、1034ms）；0 tool / 0 task / 0 failure；snapshot hash 与 10 个 Skill 列表一致，且不含 `execution-export`（目标用户无授权）；`truncated=false`、`complete=true`。
- 结论：同租户跨用户导出是设计边界（不查询目标 Run 的 user_id/agent_id），包内容属于目标 Run，不是当前导出 Run。

待确认的小问题（不影响数据准确性，均非本需求引入）：

1. `report.md` 的“耗时”行直接渲染了 Python dict 字面量（`{'elapsed_seconds': ...}`），人读格式不美观。该行来自 origin/main 既有 Console 导出渲染（`ca1bfba4`），本需求未改动。
2. `execution.agent.name` / `execution.actor.name` 为 null，只有 ID；Console 审计列表能显示 demo01 / Jahan02。该视图来自 origin/main 既有 Console 导出（`ca1bfba4`），本需求未改动。
3. 包内没有说明 `ASSISTANT_DELTA` 被排除，导致 DB 24 条事件、包内 `event_count=10` 看起来像少数据；实际是流式增量去重，原导出查询即排除 delta。

## 企微手工导出 Jahan02 后台任务（2026-12-08）

操作：Jahan 在企微对话中手工导出 Jahan02 的 Task `f42614bf-013d-413c-8b57-9e01b85479ed`（REMINDER，3 条 task_event，无子任务）。

发现两个真实数据问题（已修复）：

1. `report.json.tasks[0].events` 与 `tasks.csv` 的 events 列重复：DB 只有 3 条（QUEUED/CLAIMED/COMPLETED），导出为 6 条（seq 1/2/3 各出现两次）。根因是 `_TASK_CHILD_SQL` 递归包含根 Task，`task_bundle` 又用同一批 ID 查 `task.task_event.children`，根事件被重复归组。
2. `report.json.summary.event_count` 为 0，但 `timeline`、`events.csv`、artifact metadata 都是 3。TASK 的 timeline 来自 `task.task_event`，`_summary` 却只数 `runtime.canonical_event`。

修复：

- `task_bundle` 查询子任务事件前排除根 Task ID；根事件只来自 `task.task_event`。
- `_summary` 的 `event_count` 改用最终 `timeline` 长度，与渲染元数据一致。
- 回归测试：`test_task_bundle_keeps_root_events_out_of_child_events`，并扩展截断测试断言 `tasks[].events` 与 `summary.event_count`。
- 验证：`tests/console_platform/test_execution_export*.py` 33 passed；mypy 2 files clean；ruff clean。

说明：用户下载的现有 zip 是修复前生成的，仍显示 6 条重复事件和 `summary.event_count=0`；服务重载后重新导出应恢复为 3 条。`report.md` 耗时 dict 与 agent/actor 名称为 null 的既有展示问题按用户要求暂缓。

## 任务导出修复后的企微复验（2026-12-08 08:35/08:36 UTC）

- 08:35:39 重新导出成功：artifact `5dbaa40b-f452-4d5e-9a58-ab54c5aa8e6e`，4,730 bytes，sha256 `0303bc45...`，`tasks.csv` 与 `report.json.tasks[0].events` 均为 3 条（seq 1/2/3），`summary.event_count=3`，`DELIVERED`。证明根任务事件去重与 TASK event_count 修复生效。
- 08:36:05 在 `/new` 新会话再次导出失败：模型同一轮同时调用 `get_task` 与 `export_execution_record`；`get_task` 按当前用户范围查不到 Jahan02 的 Task，返回 `COMMON_NOT_FOUND`，被映射为 STOP，宿主按确定性失败跳过同轮 `export_execution_record`（`TOOL_NOT_EXECUTED`），Run 以 `RUN_TOOL_FAILURE_UNRESOLVED` 结束。
- 结论：失败不在导出渲染/Console API；导出工具是 tenant 范围，本身可以导出 Jahan02 的 Task（08:35 已证明）。这是模型多做了 `get_task` 预检，而任务中心是当前用户范围。临时规避：明确要求“直接调用 export_execution_record，不要先查 get_task”。

## 验收反馈修复：get_task 预检阻断导出与错误文案（2026-12-08）

问题：用户已给出 Task 执行 ID 时，模型仍会先调 `get_task` 预检；任务中心只返回当前用户可见任务，跨用户 Task 返回 `COMMON_NOT_FOUND`，被映射为 STOP，宿主跳过同轮 `export_execution_record`，用户看到统一的“目标不存在或当前不可见”。

修复：

- `export_execution_record` 工具说明和 `skills/execution-export/SKILL.md` 明确：用户已给出 task execution ID 时直接导出，不要用 `get_task` 预检；导出按 tenant 解析。Skill 版本 1.0.1，zip 已重建。
- `BackgroundTaskToolSet` 中只读 `get_task` 的 `COMMON_NOT_FOUND` 不再映射为外部动作/STOP；它是普通工具失败，允许同轮后续独立调用继续。
- 失败文案新增 `get_task` 专用提示：`当前用户的任务列表中没有这个任务`，下一步说明任务中心只显示当前用户任务、其他用户的执行记录可按 ID 直接导出；该提示同时进入模型可见的工具错误 cause/next_step 和最终用户文案。其他工具的 `COMMON_NOT_FOUND` 仍保留统一的非枚举文案。
- 回归测试：`test_get_task_not_found_does_not_hard_stop_the_run`、`test_get_task_not_found_is_explained_as_user_scope`、`test_get_task_not_found_explains_user_scope_instead_of_generic_absence`、导出工具描述与 Skill 文案断言。
- 验证：相关 pytest 690 passed；mypy 3 个源文件 0 error；ruff clean。

注意：Skill 文案更新需要重新导入 `execution-export` 1.0.1 并在 Console 重新绑定/审批；工具说明与 `get_task` 处置修改在服务重启后生效。

## 修复后重新导出复验（2026-12-08 08:47 UTC）

- Run `1f54bb20-5080-458f-8299-a31cc8fe1811` COMPLETED；工具只有 `export_execution_record`（OK）与 `deliver_artifact`（OK），本次没有再调用 `get_task`。
- 新 artifact `77b0f915-c08a-4b75-bdc5-6f0a79c44e60`，4,732 bytes，sha256 `46280304...`；用户下载目录 7 个文件的 SHA256 与该 artifact zip 内文件逐一一致。
- `tasks.csv` 与 `report.json.tasks[0].events` 均为 3 条（seq 1/2/3），`summary.event_count=3`，无重复、无截断。
- `report.md` 耗时行仍是 Python dict 字面量；`agent.name` / `actor.name` 仍为 null。两项既有展示问题按用户要求暂缓。

## 基于已生效 Skill 建草稿的路径修正（2026-12-08）

问题：`read_skill_resource` 是文本资源读取器，按 SKILL.md 逐文件重建会漏掉脚本、二进制和其它包成员；而把 `export_skill_package` 当成自建 Skill 的必经步骤也不合适——那是导出到聊天文件的路径，不是普通用户改草稿的底层能力。

修正：

- `skill_draft`（action=`import`）新增 `skill_key`：直接按当前 Run 生效 Skill 的原始包读取，字节级导入草稿，不依赖 `execution-export` 授权，也不需要先导出文件。
- `skill_key` 与 `artifact_id` 互斥；`skill_key` 不存在或不在当前 Run 时返回 `SKILL_NOT_EFFECTIVE`。
- `self-skill-creator` 的 Step 2c 改为直接 `skill_draft import skill_key=<原 Skill key>`；明确不要用 `read_skill_resource` 逐个读文件重建。
- `read_skill_resource` 保持文本读取契约不变；整包复制走 draft import，避免二进制被 UTF-8 解码损坏。
- 回归测试：`test_import_from_effective_skill_reads_the_snapshot_package`、缺失 Skill、互斥参数、catalog 装配；相关 61 passed；`mypy apps packages` 736 files clean。

注意：`self-skill-creator` 0.1.6 zip 已重建，需要重新导入 Console；Runtime 需要重启加载 `skill_draft` 新参数。

## GPT review 修复复检（2026-12-08，未提交）

按 review 结论复检并修复：

- 授权身份：`execution_export_enabled` 要求 `key=execution-export` 且 `source == ADMIN 且 user_scope == SELECTED`；USER 同名 Skill 不再生效。
- 未知写门禁：同操作/重叠写目标在派发前返回 `TOOL_RETRY_UNSAFE`；独立目标继续，重复失败仍由阈值收口。
- 交付语义：`DeliveryRequest.file_only` 传到 gateway/WeCom；超限不签发/发送取件链接；导出工具对 `FAILED/DEGRADED` 返回 typed `DELIVERY_FAILED`。
- 导出最终化：max_events 精确、max_bytes 硬上限、非终态 complete=false、TASK 计数使用 task event 键；本地复现 max_events=3 返回 3、TASK 65→40 summary/header 一致、1024 字节预算明确报错。
- 去重：正式包路径用冻结 artifact_id，草稿用实际 draft_id + revision；草稿按 ID 直接取 archive，不走 key 转查。
- 包根：单层包装 `sample/SKILL.md` 导入归一化为 `SKILL.md`。
- argv：超长整数/非有限数返回 `SKILL_INVOCATION_INVALID`。
- 性能：读快照后释放 DB 连接，渲染转线程，导出客户端复用 egress 非控制池。
- 配置清单：`regen_config_inventory.py` 重生成，AST 门禁通过。

验证：TASK-009 声明 pytest 315 passed；`mypy apps packages` 736 files 0 error；spec delta dry-run 通过（RULE-013/RULE-007/RULE-021）。工作区保留未提交改动。

## CI runtime 验收修复（run 48063873255，2026-12-08）

- 失败：`tests/acceptance/runtime/test_skill_results_conversation.py::test_real_review_findings_then_repaired_draft` 在 create 后立即写文件时 404。根因是 create 响应先返回、`get_session` 的提交在响应 teardown 才执行，随后请求读不到新草稿。
- 修复：内部草稿 create/apply/write/delete/submit 端点在返回前显式 `session.commit()`，保证顺序请求可见；read/archive 仍保持事务内锁语义。
- 复验：该 acceptance 用例通过；draft diagnostics/draft tools/draft import 53 passed；mypy/ruff 通过。
