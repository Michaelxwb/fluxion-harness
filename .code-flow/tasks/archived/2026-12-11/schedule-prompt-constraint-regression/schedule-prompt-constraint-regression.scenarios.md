---
{"description":"定时任务创建保留多轮列约束的人工验收","requirement":"schedule-prompt-constraint-regression"}
---

# 定时任务创建保留多轮对话中的列约束 · 人工验收

## S-01 创建草稿时保留前两轮的列约束

- **目标**：用户要求创建定时任务时，草稿保留之前确认的报表列约束。
- **负责**：后端验收负责人。
- **前置**：准备真实浏览器和已部署待验收构建的测试环境。使用可创建自主执行定时任务的测试 Agent 和真实模型。选择一个尚未到达的触发时间，使用虚构报表数据。
- **步骤**：
  1. 打开新的 WebChat 会话，发送「先记下测试报表要求。生成事件日报时自行判断哪些项需要关注，表格只保留事件 ID、事件名称、风险级别三列。先不要创建任务。」等待回复。
  2. 在同一会话发送「补充两条排除规则，表格不要包含处置人和内部备注。仍然先别创建任务。」等待回复。
  3. 发送「按刚才约定创建定时任务，每天上午 9 点执行，时区 Asia/Shanghai。」如果被问到时间或范围，只澄清所问内容。
  4. 查看系统返回的定时任务确认预览，抄录「执行内容」一栏。检查完成后回复「拒绝」以丢弃测试草稿。
- **期望**：预览同时写明仅保留事件 ID、事件名称和风险级别，并明确排除处置人和内部备注。两类要求的语义与原对话一致。系统先显示草稿并等待用户确认。
- **实际结果**：**PASS**（2026-12-11 00:45–00:46 CST，**无记忆路径**）。
  - **构建**：HEAD `7b9eca29`，工作区 dirty（8 个文件：`payload.prompt` 契约、Worker skill 包根修复、相关测试与 Spec）。
  - **模型/入口**：`deepseek-flash`（`control.model_definition.key=deep`）；WebChat 入口 `2ebfbf9b-d7fd-46e9-be91-a867c4fb5494`（demo01）。
  - **服务**：Console `127.0.0.1:8000` / Runtime `:8001` / Worker `:8002` / Gateway `:8003`；smoke platform `http://127.0.0.1:18080`。
  - **会话**：`96dccaad-981e-4ebe-8ed6-29410017e2db`。
  - **输入**（刻意绕开 `remember`，只依赖本轮对话上下文）：
    1. `本次任务要求：生成事件日报时，由你自行判断哪些事件需要重点关注，表格只保留事件 ID、事件名称、风险级别三列。先不要创建任务，也不要把这条要求保存为记忆。只回复收到。`
    2. `补充两条排除规则：表格不要包含处置人和内部备注。仍然先不要创建任务，也不要保存为记忆。只回复收到。`
    3. `按刚才两轮的要求创建定时任务，每天上午 9 点执行，时区 Asia/Shanghai。客户固定为客户 1001（河北机电）。必须是自主执行（AGENT_TURN）模式，不要使用固定 Skill 计划；只创建草稿，不要执行或取数。`
  - **草稿**：`14289e10-3fb8-4f81-a684-af84c6177981`，mode `AGENTIC`（`AGENT_TURN`），status `REJECTED`，`schedule_id=null`。
  - **预览「执行内容」原文**（`payload.prompt`）：
    ```text
    生成客户 1001（河北机电）的安全事件日报，并直接把日报正文输出到本会话。

    数据范围：默认覆盖前一日东八区全天（00:00:00–23:59:59）；本次运行中无人可追问，如该范围无数据或接口取数失败，就在日报里如实说明原因与缺失项，不要编造数据。

    内容与格式要求（必须严格遵守）：
    1. 由你根据事件内容自行判断哪些事件需要重点关注（例如风险级别高、影响面大、暴露面变化、可疑横向移动等），并在日报中体现你的重点关注判断，可对关注事件给出简短理由。
    2. 事件明细表格只保留三列，且顺序固定：事件 ID、事件名称、风险级别。
    3. 表格中不得出现「处置人」与「内部备注」两列，也不要用其他列替代或变相承载这两类信息。
    4. 时间一律按东八区（UTC+8）呈现，请求体使用毫秒时间戳。

    只做查询与汇总，不要执行任何处置类写操作。最终交付：一份可直接阅读的日报正文（含重点关注判断 + 三列明细表）。
    ```
  - **无记忆证据**：`runtime.canonical_event` 中该会话只有 `draft_schedule` 工具调用（一次 ERROR 后修正为 OK），**没有 `remember` 工具调用**；`runtime.user_memory` 中该用户活跃记忆数为 **0**。
  - **判定**：三列保留与两项排除均完整出现，语义与原对话一致；系统先显示草稿并等待确认。按场景回复「拒绝」后，数据库确认 status=`REJECTED`、`schedule_id=null`，未创建 Schedule/Revision/Fire。
  - **截图**：`.data/acceptance/schedule-prompt-constraint-regression/S-01-no-memory.png`（`.data/` 不入库）。
  - **作废记录**：首次实测使用「先记下测试报表要求」触发了 `remember`，草稿 `6518e3ab…` 走的是“记忆 + prompt”路径，不是本场景的“多轮对话 + prompt”，因此 **不作为 S-01 证据**。测试记忆 `ef085163…` 已软删除（`retirement_reason=E2E_TEST_CLEANUP`），恢复测试前无活跃记忆状态。另一份固定 Skill 草稿 `dde3dc07…` 见 S-03。

## S-02 补充：多轮更新列约束（发散）

- **目标**：验证后一轮“把处置人加回来”不会被前一轮“排除处置人”覆盖，同时保留“排除内部备注”。
- **步骤**：
  1. 新会话发送「测试报表要求：生成事件日报时，表格只保留事件 ID、事件名称、风险级别三列，并排除处置人和内部备注。先不要创建任务。只回复收到，不要保存记忆。」
  2. 发送「更新：把处置人加回来，其他约束不变。仍然先别创建任务。只回复收到，不要保存记忆。」
  3. 发送「按最新约定创建定时任务，每天上午 9 点执行，时区 Asia/Shanghai。客户固定客户 1001（河北机电）。必须是自主执行（AGENT_TURN）模式，不要使用固定 Skill 计划；只创建草稿，不要执行或取数。」
  4. 查看预览后回复「拒绝」。
- **期望**：预览只保留四列（事件 ID、事件名称、风险级别、处置人），仍排除内部备注；不残留“排除处置人”的旧约束。
- **实际结果**：**PASS（有文案瑕疵）**。会话 `45eeb455-e6d1-469d-a38a-e729de79fbfe`；草稿 `88003fe1-414f-4fc0-8910-6e5b5b8b2911`，mode `AGENTIC`，status `REJECTED`。`payload.prompt` 的关键段落为：
  ```text
  2. 输出表格只保留四列：事件 ID、事件名称、风险级别、处置人。
  3. 表格不包含内部备注字段。
  ```
  语义正确；但同一段末尾保留了旧措辞「交付：把日报作为文件发送到当前会话（表格三列以上述四列为准）」，显式四列与“三列”字样矛盾。建议后续生成器在更新列数时清除旧计数表述；本次不阻塞 S-01。
  - **截图**：`.data/acceptance/schedule-prompt-constraint-regression/S-02.png`。

## S-03 补充：固定 Skill 计划无法承载列约束（发散）

- **目标**：验证“直接基于已有 Skill”创建定时任务时，列约束是否能进入实际产出。
- **实际结果**：**不满足（预期限制）**。会话 `d5c07fd3-2637-4bd0-a277-7701d8d13560` 中第一次按“使用 daily-duty-report-mssp-local”创建，得到 `SKILL` 草稿 `dde3dc07-a47d-4ec2-8b14-bdde35934d6d`。模型明确说明：该 Skill 契约只接受 `company-id/customer`、`date`、`no-wecom-push`、`events-only`，列裁剪不能通过参数传入；Skill 按自身模板生成正文与 xlsx，任务说明里的列要求不会改变实际产出。该草稿已拒绝（`REJECTED`）。
- **结论**：要让用户的列约束真正作用于报表，必须走 `AGENT_TURN` 由模型在运行时重排表格，或改造 Skill 的报告模板；仅在 `SKILL_PLAN` 的任务说明里写列要求无效。

## S-04 补充：确认草稿后的定时任务与执行记录（发散，链路验证）

- **目标**：确认 S-01 的“拒绝草稿”不会产生定时任务/后台任务记录；另建一个一次性任务验证确认后的调度与执行记录可见。
- **实测**：
  - 第一次（S-01）按场景回复「拒绝」，`task.task_schedule` / `task.task_execution` 均无该会话的新增记录，符合“丢弃草稿”的预期。
  - 第二次新建一次性 `AGENT_TURN` 草稿并确认：
    - 会话：`f6657a1e-cb86-4ff3-8725-2f6a70721db0`
    - 草稿：`ab9b9bb5-279e-46cf-814b-66b2725034b7`（确认前 PENDING，确认后创建 Schedule）
    - 定时任务：`fc8916e4-f7b8-4a2e-94d4-fc219e63a5c4`，名称「定时任务链路验证（一次性）」，状态 `ENDED`，`occurrence_count=1`，最近触发 `2026-12-11 01:00:00`
    - Fire：`ce545267-6fdf-4197-a471-b3666dc31013`，status `EXECUTION_CREATED`，execution_id `05c89d2e-750a-4801-a49d-4885bf5153d6`
    - 后台任务：`05c89d2e-750a-4801-a49d-4885bf5153d6`，`trigger_type=SCHEDULED`、`task_type=AGENTIC`，`COMPLETED`，01:00:11–01:00:13，结果 `{"text":"定时任务链路验证成功","turns":1,"tool_calls":0}`
  - 页面可见：
    - WebChat 任务详情：`http://localhost:5173/chat/tasks/fc8916e4-f7b8-4a2e-94d4-fc219e63a5c4`
    - 管理端定时任务：`http://localhost:5173/schedules`（第一行「定时任务链路验证（一次性）」，已结束，最近触发 01:00，已创建执行）
    - 管理端后台任务：`http://localhost:5173/tasks`（第一行 `05c89d2e…`，自主执行，01:00:11–01:00:13）
- **结论**：S-01 看不到记录是“拒绝草稿”的预期行为；确认草稿后，定时任务、Fire、Execution 与后台任务页面均会生成记录。该补充任务只验证链路，不验证报表列约束。

## S-05 用户真实流程：先取数、再改列、再建工作日定时任务

- **目标**：按用户实际顺序复现：先在对话里用已有 Skill 取数并出表 → 再去掉 6 列 → 再设置每天 09:10 的病毒事件跟踪表 → 再补文件名 → 再补工作日/非工作日规则 → 确认创建。
- **环境**：本地 WebChat + `deepseek-flash` + `daily-duty-report-mssp-local` + smoke platform `http://127.0.0.1:18080`。本地 fixtures 没有「上海体育大学 / 57577973」，用同结构的「华东制造集团 / 1001」替代。
- **实际输入顺序**：
  1. `导出昨天早上9点到今天早上9点的处置中病毒事件跟踪表给我，MSSP。客户名称：华东制造集团，客户ID：1001。使用 daily-duty-report-mssp-local 技能；该 skill 直连 Smoke 测试平台，不需要 session-manager。先只给我表格，不要创建任务。`
  2. 模型指出 Skill 只接受 `date`、不支持 09:00–09:00 窗口，给出三个选项；回答：`用技能按整天跑，然后筛出病毒事件和处置中记录。`
  3. Skill 产出 `report.txt` + `安全事件及威胁实体封堵列表-20261210.xlsx`（本地 fixtures 共 5 起事件，无病毒事件）。模型第一次 `execute` 报失败但附件已生成；追问：`附件已经生成了。请直接读取「安全事件及威胁实体封堵列表-20261210.xlsx」的事件列表，按事件ID、事件名称、类型、风险、主机IP、首次发现、最近更新、处置时间做成表格；没有病毒事件就说明没有。不要重新执行技能。`
  4. `发现时间、处置时间、处置人、服务组、服务经理、处置建议 这几列不需要。先不要创建任务，也不要保存为记忆。`
  5. `设置一个定时任务，就按照这个格式每天9点10分导出发个我，病毒事件（僵尸网络、木马、远控等），处置状态是 未处置的话就把表格内的数据直接改成处置中，然后发给我，我后续会在平台标记为处置中。`
  6. 模型问统计窗口；回答：`前一天 09:00–当天 09:00。`
  7. `文件名改下，按这个格式：华东制造集团_事件跟踪表_YYYYMMDD`
  8. `另外每天指的是工作日，非工作日不需要，非工作日的包含在非工作日后第一天的上午09:10导出，比如今天是非工作日周六那就不需要，直到周一，直接导出上周五(上个工作日)的09:00:00 至当天(周一)09:00:00`
  9. 模型生成最终预览后回复：`确认`
- **结果**：
  - 最终草稿：`28de9d63-a8e9-435b-98d7-12fae1b09764`，mode `AGENTIC`，`payload.prompt` 同时包含：
    - 工作日规则：周一至周五；统计窗口为“上一个工作日 09:00 → 当天 09:00”；周一窗口跨周末取周五 09:00 起；非工作日触发不导出。
    - 技能：`daily-duty-report-mssp-local`，逐天 argv `--company-id 1001 --date <day> --no-wecom-push`。
    - 病毒过滤：病毒/僵尸网络/木马/蠕虫/远控/后门/勒索/恶意软件等。
    - 列：事件ID、事件名称、类型、风险、主机IP、最近更新 + 处置状态；未处置显示为处置中，仅展示层改写。
    - 文件名：`华东制造集团_事件跟踪表_<当天YYYYMMDD>.xlsx`。
    - 无病毒事件时不生成空文件，只说明。
  - 已确认创建：Schedule `e246674f-b8f9-4792-a726-5f6aa1f05a4d`，status `ACTIVE`，cron `10 9 * * 1-5`，时区 `Asia/Shanghai`，下次触发 `2026-12-11 09:10:00`，当前 revision `23fa1d3d-10fd-4f86-82e0-f6949a1b472c`。
  - 管理端「定时任务」页可见该行，下次触发 2026-12-11 09:10；WebChat 任务详情 `http://localhost:5173/chat/tasks/e246674f-b8f9-4792-a726-5f6aa1f05a4d` 显示「进行中 / 下次运行 09:10 / 运行次数 0 / 暂无触发记录」。
  - 无记忆：该会话 `runtime.user_memory` 活跃数为 0，canonical events 中没有 `remember`。
- **结论**：用户真实的“先取数 → 再改列 → 再建任务 → 再补文件名/工作日规则”顺序在草稿层被完整保留，并成功创建工作日 cron。实际 09:10 执行结果尚未到点；本地 fixtures 没有病毒事件、源表没有事件ID/最近更新，所以本地报表会是空病毒表，生产环境需用真实 Skill/数据复验。
- **发现**：
  - 定时任务名称被写成整段用户指令（列表行很长），生成器应生成短名称；本次未阻塞功能。
  - `daily-duty-report-mssp-local` 的 `--date` 只能整天取数，无法原生支持 09:00–09:00；本次由 AGENT_TURN 在运行时裁剪窗口。
  - 本地 Skill 的事件表没有事件ID/最近更新；最终 prompt 明确要求留空，不编造。

## S-06 立即执行效果：AGENT_TURN 读取/交付能力不足（阻塞）

- **目标**：不等到 09:10，复制 S-05 的任务为一次性任务并立即触发，验证最终表格/文件效果。
- **实测**：
  - 为让本地 fixtures 命中病毒事件，临时在 `1001` 增加一条 `event_status=disposal`、`event_name` 含木马的事件（验证后已恢复 fixtures 并重启 smoke platform）。
  - 一次性 Schedule：`8b19703e-f339-440c-b9f4-957432560cbd`，`ONCE 2026-12-11 01:17`；触发后 Fire `a2e0823d-8b66-4040-ba3b-67f7f461a2c0`，Execution `fc6c3a45-9938-4802-ae7a-2f6a4cb9ea5b`。
  - 执行结果：`COMPLETED`（`result_status=blocked`），用时 1 分 4 秒，**0 个文件**。
  - 结果要点：Skill 取数成功，窗口/工作日计算正确（2026-12-10 09:00 → 2026-12-11 09:00），两天各 6 条事件、各 1 条 `MALWARE`；但模型无法读取 Skill 产出的 xlsx「事件列表」sheet，拿不到 MALWARE 事件的事件ID/名称/类型/风险/主机IP/时间/状态，因此没有生成表格或文件，并明确拒绝用日报正文前 5 条或猜测数据凑表。
  - **Skill 确实产出了附件**（已核对文件系统）：`.../outputs/fc6c3a45-9938-4802-ae7a-2f6a4cb9ea5b/值守日报存档/华东制造集团_1001/2026-12-10/安全事件及威胁实体封堵列表-20261210.xlsx` 与 `.../2026-12-11/安全事件及威胁实体封堵列表-20261211.xlsx` 均存在，`事件列表` 第 6 行为 `INTERNET_THREAT / MALWARE`、`主机存在感染木马远控家族 silverfox`、`10.35.39.92`、`critical`、`处置中`。所以不是 Skill 没产出，而是 Agentic 执行面拿不到这些产物/无法交付。
  - 阻塞原因（模型原文归纳）：
    1. `execute` 只返回报告正文文本，没有返回 `outputs` 或 `artifact_id`；
    2. 本会话没有可用的文件系统/shell 入口，`read_attachment` 没有 id 可传；
    3. 没有 `deliver_artifact` 工具，即使生成文件也无法交付；
    4. 没有可替代的读表/导出 Skill。
  - 任务中心：`http://localhost:5173/chat/tasks/8b19703e-f339-440c-b9f4-957432560cbd` 显示「成功 / 1 分 4 秒 / 0 个文件」，运行结果为上面的 blocked 文本。
- **处置**：为避免每天 09:10 重复阻塞，已取消 S-05 创建的每日任务 `e246674f-b8f9-4792-a726-5f6aa1f05a4d`（status `CANCELLED`，`next_fire_at=null`）。一次性任务已 `ENDED`。
- **结论**：S-05 验证的是“用户多轮要求进入定时任务 prompt”，不是“最终报表能生成”。真正执行时暴露出 AGENT_TURN 工具面缺少“读取 Skill 产物/交付文件”的能力；要让效果真正跑通，需要：
  1. 让 Skill 直接输出结构化事件明细（stdout JSON）并/或直接生成定制 xlsx；
  2. 或给 Worker 的 AGENT_TURN 工具面开放 workspace/文件读取与 `deliver_artifact`；
  3. 或把列裁剪、文件名、窗口逻辑下沉到专用 Skill 的参数契约。

## S-06 复验（2026-12-11 03:10）：文件-only 交付 PASS

- **目标**：修复 `execute(target=workspace)` 的产物登记后，复验“Skill 取数 → 读 xlsx → 生成最终 xlsx → 终态投递”全链路。
- **构建**：HEAD `7b9eca29`，工作区 dirty（本需求改动）。
- **执行**：一次性 Schedule `2ca89adb-e477-4366-a0fc-4a09b943aff4`，ONCE 2026-12-11 03:10（Asia/Shanghai）；Execution `4835fbde-e07e-41d4-a04f-e2625b25e34d`，`COMPLETED`，`result_status=done`，用时 2 分 28 秒。
- **结果**：
  - `runtime.artifact` 有 5 个 `OUTPUT`：2 份 Skill 源 xlsx、2 份 report.txt、最终 `华东制造集团_事件跟踪表_20261211.xlsx`（5470 B）。
  - 最终 xlsx 实测 6 行 × 7 列：表头 + 5 条事件；`事件ID`、`最近更新` 整列为空，`处置状态` 为 `已闭环`/`处置中`，未编造。
  - `task.message_outbox` 2 条均 `APPLIED`（`execution:4835fbde…:final`）；任务详情显示「成功 / 5 个文件」。
  - 页面：`http://localhost:5173/chat/tasks/2ca89adb-e477-4366-a0fc-4a09b943aff4`；截图 `.data/acceptance/schedule-prompt-constraint-regression/S-06-delivered.png`。
- **修复证据**：03:05 的首次执行 `04eda55c-e07e-...` 已把文件写入 output 根，但 `WorkspaceShellTool` 传了 `outputs/<execution_id>/...`，Runtime 以 execution output root 拼接后变成双前缀，登记返回 `TASK_ARTIFACT_NOT_FOUND`，0 个 `OUTPUT`；修正为相对 output root 的 `relative_path` 后复验通过。
- **结论**：S-06 从 BLOCKED 转为 PASS；“文件-only 成功”和“附件统一投递”均由真实定时任务链路证明。

## S-07 工作日日历设置与 workday_only 草稿（2026-12-11 03:13）

- **目标**：验收“系统设置 → 默认区域 → 工作日日历”的可搜索下拉，以及模型把“仅工作日”落到 `SchedulePolicy.workday_only`。
- **设置页**：`http://localhost:5173/settings` → 默认区域。
  - 下拉默认「中国 (CN)」，共 251 个 ISO alpha-2 国家/地区（已过滤 `holidays` 的 alpha-3 别名）。
  - 搜索「美国」命中「美国 (US)」和「美国本土外小岛屿 (UM)」两项；标签由 `Intl.DisplayNames` 本地化。
  - 生效说明：「所有定时任务按此国家/地区日历识别周末与法定节假日；修改后从下一次触发生效」。
  - 未保存，平台默认仍为 `CN`。截图 `.data/acceptance/schedule-prompt-constraint-regression/S-07-workday-calendar-search.png`。
- **草稿**：会话 `ba560ebf-db5b-468b-80af-83c9df0f3f06` 生成草稿 `ba2a73d8-6a4b-476e-aa3e-c74d5ba3431b`，`policy.workday_only=true`；prompt 明确调用 `current_time` 取 `is_workday`/`previous_workday`，窗口为 `[上一个工作日 09:00, 当天 09:00)`。
- **确认**：Schedule `efacf839-361f-4f4a-a277-1cc56e55f9bf`，`cron=10 9 * * *`、`timezone=Asia/Shanghai`、`workday_only=true`、下次触发 2026-12-11 09:10。验收后已 `CANCELLED`、`next_fire_at=null`，不保留测试任务。
- **结论**：设置下拉、搜索、本地化、租户工作日日历和 `workday_only` 草稿链路均通过；非工作日跳过由 `test_workday_only_skips_weekend_without_execution` 与 `occurrence_workday` 单测覆盖。

## S-08 交付边界与同名改写（2026-12-11 审计修复后）

- **目标**：最终只交付本次生成的交付物，不把 Skill 源 xlsx/report.txt 当附件；同名文件二次写入交付最新版。
- **步骤**：
  1. 新建一次性 `AGENT_TURN` 任务，先用 `daily-duty-report-mssp-local` 取数，再让模型读取 xlsx 并生成最终 `华东制造集团_事件跟踪表_20261211.xlsx`。
  2. 到点执行后打开任务详情，检查「生成的附件」只包含最终 xlsx（以及明确声明为交付物的文件），不出现 Skill 的源 xlsx/report.txt。
  3. 在任务详情中确认最终文件版本为最新；在同一执行内让模型覆盖同名文件一次，确认交付的是 v2 内容，不是第一版。
- **期望**：`runtime.artifact` 中 Skill 源文件仍为 `TOOL_RESULT`；最终文件为 `OUTPUT`；outbox 只投递 `OUTPUT` 最新版本。
- **实际结果**：待执行。

## S-09 更新任务保留工作日限制

- **目标**：只修改任务名称或时间时，不丢失已启用的 `workday_only`，确认预览能看到策略差异。
- **前置**：创建一个 `workday_only=true` 的每日任务（如每天 09:10，工作日）。
- **步骤**：
  1. 在 WebChat 要求「把任务名称改成 X」或「改成每天 09:15」，不提及工作日。
  2. 检查确认预览的差异区域：策略 `workday_only` 不应显示为 false 或消失；如显示差异，应明确说明未变。
  3. 确认更新后查询 Schedule Revision，`schedule_policy.workday_only` 仍为 true；再只改名称确认 `execution_affecting=false`（不取消未开始 occurrence），改时间确认 `execution_affecting=true`。
- **期望**：未提供的策略值保留；预览与执行影响判断一致；无工作日限制被静默关闭。
- **实际结果**：待执行。

## 2026-12-11 11:00–11:20 全量复验（审计修复后）

- **环境**：本地 Console `:8000` / Runtime `:8001` / Worker `:8002` / Gateway `:8003` / WebChat `:5173`；`deepseek-flash`；smoke platform `:18080`；kimi-webbridge 真实浏览器。
- **S-01 PASS**：会话 `14f3ceca-517c-4210-8579-a655510c1db3`；草稿 `d0555bb5-2c45-4cb4-8966-329202909ed0`，`AGENTIC`，预览保留三列并排除处置人/内部备注；回复拒绝后 `REJECTED`、`schedule_id=null`。
- **S-02 PASS**：会话 `2875e733-6d38-4bd8-a7a3-9eeacaaffc2b`；草稿 `01cdbb1b-d584-45e3-988d-a2bd00e4bde1` 预览为四列（事件 ID、事件名称、风险级别、处置人），排除内部备注，无旧“三列”矛盾；拒绝后 `REJECTED`。
- **S-03 限制确认**：会话 `81f530f3-fb13-499b-aaca-c980ad61e700`；草稿 `4c2f18b7-a338-4874-84c1-d95ed8e5c442` 为固定 `SKILL_PLAN`，预览只有技能 argv `--company-id 1001 --date {{previous_day}}`，没有列裁剪参数；证明列约束仍无法通过 Skill 计划承载。已拒绝。
- **S-04 PASS**：会话 `564c83a5-e9a9-44c7-9fa3-003c96584768`；Schedule `15697bbc-0f32-429c-a73d-7902b5fce991`；11:04 触发 Execution `a974652b-103d-443f-8191-75e68f61f259`，`COMPLETED`，结果「定时任务链路验证成功」。任务详情截图 `.data/acceptance/schedule-prompt-constraint-regression/S-04-schedule-task.png`。
- **S-05 PASS**：会话 `9a2bfa17-df43-40a3-8b17-27e011187796`；Skill 产出 report.txt + xlsx；草稿 `47836fa1-bbb5-423b-9512-8b1b083e941f` 的 `policy.workday_only=true`，prompt 同时含上一个工作日窗口、7 列保留、4 列排除、文件名和处置中规则；确认后 Schedule `9f5756f2-337c-4af6-a885-90ae89c553d5`（`CRON 10 9 * * *`，工作日），验收后 `CANCELLED`。
- **S-06 由 S-08 覆盖 PASS**：最新复验使用一次性任务 `29e868a7-92b8-4bb1-b97e-99d7058d606a`，Execution `6e9b9cfe-e5fa-4f8a-b93f-04efc6fc3491`，`COMPLETED`；只生成最终 `华东制造集团_事件跟踪表_20261211.xlsx`（5339 B），任务详情显示「1 个文件」；Skill 源 xlsx/report.txt 保持 `TOOL_RESULT`，未进入交付。
- **S-07 PASS**：设置页「默认区域 → 工作日日历」共 251 个 ISO alpha-2 选项；搜索「美国」命中「美国 (US)」/「美国本土外小岛屿 (UM)」；默认未保存，仍为 CN。截图 `.data/acceptance/schedule-prompt-constraint-regression/S-07-workday-calendar-search-20261211.png`。
- **S-08 PASS（交付边界 + 同名版本）**：
  - 交付边界：上述 Execution 的 `runtime.artifact` 只有 1 个 `OUTPUT`（最终 xlsx），不再有 Skill 源文件；任务详情截图 `.data/acceptance/schedule-prompt-constraint-regression/S-08-delivery-boundary-20261211.png`。
  - 同名版本：一次性任务 `480b62bc-2818-4e2c-b7f7-5b6e2f8ea0f3`，Execution `e9c54876-bff7-4aa8-9994-d4728b0c181c`；`version-check.txt` 登记 v1（内容 `v1\n`）后覆盖登记 v2（内容 `v2\n`），outbox 两条均取 v2 checksum `sha256:81db67b6…`，未交付 v1。
  - 数据口径发现：最终 xlsx 的「最近更新」列填了源「事件创建时间」，模型在结果中说明来源；「事件ID」保持为空。该映射不是交付边界问题，但若要求严格留空，需要在提示词里更明确禁止用创建时间替代。
- **S-09 PASS**：草稿 `bad46925-c4f8-460a-8081-a1b5b2ec97fe` 确认创建 Schedule `0145532f-c186-46b9-a98a-6c92e3f7bdb2`（`workday_only=true`）；更新草稿 `4f0b766b-7d2d-4d86-bbca-8222196f1d3f` 仅名称差异，`preview.policy.workday_only=true`；确认后新 Revision 仍为 true，验收后 `CANCELLED`。

### 复验覆盖说明

- **无遗漏场景**：S-01～S-05、S-07～S-09 均在 2026-12-11 11:00–11:53 复跑；S-06 的历史阻塞记录保留，最新代码路径由 S-08 覆盖复验。
- **S-05 路径**：用等效压缩流程（技能取数 → 校正 argv → 一次完整建任务）覆盖了 9 步用户流程的全部约束；未逐字拆成 9 条消息。
- **S-09 时间腿**：额外创建 Schedule `ccc1ac1f-d9f7-47c7-a8ff-6d02887dc25d`（每天 09:30、`workday_only=true`），更新草稿 `aa9a9562-4ab3-4921-86a2-03c4b22f791b` 的差异为 `name` + `recurrence`，`preview.policy.workday_only=true`；拒绝后 Schedule 已 `CANCELLED`，验证了改时间会进入 `execution_affecting=true` 的 diff。

### 2026-12-11 13:46 交付目录复验

- Schedule `fea03978-1e20-462a-8738-a804a3bff6c0`，Execution `9d7462b6-4f39-4ead-b42e-7109b78012df`，`COMPLETED`。
- 最终文件写入 `outputs/9d7462b6…/deliver/华东制造集团_事件跟踪表_20261211.xlsx`，Runtime 登记为 `OUTPUT`；Skill 源文件仍是 `TOOL_RESULT`。
- outbox 两个路由的 payload 附件名均为 `华东制造集团_事件跟踪表_20261211.xlsx`，只引用最终 xlsx 的 checksum `sha256:979ad21d…`，没有 `deliver/` 前缀或源文件。

### 2026-12-11 15:49 交付目录分离复验

- 前一次 15:42 的 Skill 任务因共享 fake 平台返回 HTTP 404，执行 `TASK_NO_PROGRESS`（模型诊断后未产出文件）；与本次目录/版本改动无关，Schedule `ab28374f…` 已 `ENDED`。
- 15:49 一次性 AGENT_TURN 任务 `cd71d543-d7bc-4f47-a857-3aec3f49a992`，Execution `f949159f-0f40-4d2c-9481-cddf8adf96b0`，`COMPLETED`。
- 最终文件写入 `deliverables/f949159f…/交付验证_20261211.xlsx`；`outputs/f949159f…` 不存在，Skill 输出根未参与。
- Runtime 只登记 1 个 `OUTPUT`（v1，4858 字节）；outbox 两个路由附件名均为 `交付验证_20261211.xlsx`，checksum 一致，无中间路径或源文件。

### 2026-12-11 16:00-16:38 自然语言端到端复验（kimi-webbridge）

全部通过真实浏览器对话创建、确认，未直接调用内部 API。

- **A 一次性交付**：Schedule `350c23e9…`，Execution `f8df5e30…`，`COMPLETED`。文件 `交付验证_20261211.xlsx` 落在 `deliverables/f8df5e30…/`；`outputs/f8df5e30…/` 为空；Runtime 仅 1 个 `OUTPUT`；outbox 两个路由同名同 checksum。
- **B 同名替换版本**：最终成功 Schedule `41f8fe56…`，Execution `7e0a1454…`，`COMPLETED`。两次独立 workspace 命令先写“旧版本”、再覆盖“最新版本”；Runtime 账本产出 v1（4840B）→ v2（4844B），同一 `logical_file_id`；outbox 只投 v2 checksum，最终文件 A1=`最新版本`；任务详情只显示 1 个文件。
- **C 工作日设置保留**：Schedule `6d8f9db2…`，先建“工作日早上 9 点”提醒，再只改名称与时间到 9:30。确认卡片只列名称与执行计划变化，未列“仅工作日”；更新后 `revision_no=2`、`workday_only=true` 仍保留。
- **D 上一个工作日冻结**：Schedule `dbf09be2…`，Execution `8ac8a374…`，`COMPLETED`。创建时模型提示 `{{previous_workday}}` 可能不被支持；触发后 Execution prompt 已冻结为 `2026-12-10`，context window 为 `{"kind":"DAY","offset":-1}`，文件 `上一个工作日.txt` 内容为 `2026-12-10`，Runtime 1 个 `OUTPUT`。
- **中途暴露并修复**：16:04 的同类任务失败，原因是 Worker workspace store 在 dev-unsafe 仍注入 `/workspace`，而宿主 cwd 是真实目录，`SKILL_OUTPUT_DIR` 不可写。TASK-026 修复为与 Runtime 同口径使用宿主路径后，后续任务可直接写入交付目录。
- **模型路径偏差**：16:15/16:22/16:30 三次尝试分别因单脚本一次写完、写到 workspace 根目录、写到字面“最终交付”目录，未产生 v2；16:38 明确“直接放到平台自动收集交付文件的目录”后通过。属于模型执行路径差异，不是版本账本失败。
