# 定时任务预览 · WebChat 端到端执行记录

2026-12-13 · 浏览器人工验收（kimi-webbridge）· [需求](schedule-draft-preview-ux.prd.md) · [场景](schedule-draft-preview-ux.scenarios.md)

## 1. 环境

| 项 | 值 |
|---|---|
| 构建 | 本地 dev，`932223bc` + 未提交改动（83 项） |
| 服务 | Console `8000`、Runtime `8001`、Worker `8002`、Gateway `8003`、Connector `8004`、前端 `5173` |
| 数据库 | dev `localhost:5432/muad`，迁移 `0068` |
| 入口 | WebChat `http://localhost:5173/chat/2ebfbf9b-d7fd-46e9-be91-a867c4fb5494` |
| 用户 | `Jahan`（`Jahan001`），WebChat 已绑定两个企微入口 |
| Agent / 模型 | `demo-01` / `deepseek` |
| 时间 | 2026-12-13 11:18–11:30（Asia/Shanghai） |

执行方式：kimi-webbridge 驱动真实浏览器，真实前端、真实 Runtime/Worker、真实 dev 数据库。测试数据为一次性提醒，未使用真实 MSSW/MSSP 客户明细。

## 2. 执行结果

| 场景 | 覆盖内容 | 结果 |
|---|---|---|
| S-02 第 1 步 | WebChat 创建工作日 CRON 草稿（MSSP 三页签/24 列口径），核对预览后拒绝 | Runtime 预览通过；模型第二段失败（见 F1/F2/F3）；拒绝后 `REJECTED`，无任务创建 |
| S-02 第 2 步 / B-04 | 创建 ONCE + NONE 草稿并确认；只改时间再确认；改推送目标后拒绝 | 通过。Revision 2 `delivery_intent=NONE`、`run_at=03:00Z`（11:00 +08），拒绝的推送变更未生效 |
| S-02 第 3 步 | Console 任务详情：执行 Prompt 与原始请求分开 | 通过。AGENT_TURN 显示完整 Prompt + 原始请求；REMINDER 显示提醒正文，无空 Prompt |
| S-02 刷新/列表 | 刷新聊天历史、任务列表 | 通过。12 条助手消息与 6 次用户动作一一对应，无重复；测试任务只出现一次 |
| B-03 子集 | 调度历史区分执行/业务/交付 | 通过。历史行显示“已完成 / 业务结果受阻 / 消息交付发送失败”；另有一条“失败 / 未记录 / 发送失败” |
| E-01 核心 | ONCE 触发时刻过去后再确认 | 通过。平台拒绝 `SCHEDULE_NO_FUTURE_OCCURRENCE`，未补跑、未创建任务；但模型称“草稿作废”与 DB `PENDING` 不一致（F4） |
| S-01 | 企微入口创建四字段导出草稿 | 未执行：需要真实企微入口，本轮浏览器只有 WebChat |
| S-03 / E-02 / E-03 / B-02 | 真实定时触发、MSSW/MSSP 取数、投递异常、零条数据 | 未执行：需要等待真实触发及可控平台/通道故障 |
| B-01 | 未绑定推送渠道的默认 NONE | 通过（2026-12-13 12:48，独立无绑定用户 + 独立 origin，默认 NONE） |
| B-03 完整案例 | 29 次模型 / 28 次工具的生产案例 | 未执行：dev 库无 `needs_attention` 历史 fixture（仅 done/blocked） |
| B-05 | 企微与 WebChat 跨入口改时间/换目标 | 未执行：未操作真实企微入口 |

## 3. 发现

### F1（高）模型第二段泄漏内部状态、ID 和外部用户标识

用户可见证据（WebChat，2026-12-13 11:20–11:22）：

- `一次性草稿已生成（PENDING，仅创建草稿，未生效）`
- `类型：纯提醒（REMINDER）… 投递：不推送（delivery=NONE）… 并发策略 SKIP_IF_RUNNING … 冲突自检：PASSED`
- `草稿有效期到 2026-12-13 03:35 UTC 前后`
- `调度 ID：f8057deb-…`、`状态：ACTIVE`
- `投递：NONE → PUSH（企业微信「XuWen***」）`
- `草稿 26177aec… 已作废`、`平台返回：SCHEDULE_NO_FUTURE_OCCURRENCE`

根因（代码事实）：

- `apps/agent-runtime/src/muad_agent_runtime/application/task_tools.py::_draft_receipt` 把 `draft_id`、`status`、`kind`、`mode`、完整 `preview`（含依赖/预算/预检）、`resolved_plan`、`resolved_payload`、`budget_source`、`session_target`、`tools_allow`、`expires_at` 全部返回给模型；`_next_step()` 仅用提示词要求“不要重复平台细节”，没有约束输入。
- 同文件 `_confirmed_result` 返回 `schedule_id`、`schedule_status`、`draft_id`；模型直接转述。
- `apps/agent-worker/src/muad_agent_worker/api/schedules.py::delivery_targets` 的 `label` 是 `f"{route.channel}:{route.external_user_id}"`（如 `WECOM:XuWen***`），模型把它当成可信业务标签复述。

影响：违反 PRD FEAT-01“不重复平台状态和口令”、FEAT-02“不得暴露路由或外部用户 ID”、NFR-I18N-01“内部枚举与标识不直接作为用户说明”。Runtime 预览本身是干净的，问题集中在模型可见的工具回执与目标标签。

建议（未实施）：模型回执只保留业务载荷和“预览已发布”事实，删除内部 ID/枚举/计划/预算；投递目标改为“安全显示名 + 不透明匹配键”，模型只能看到显示名。仅改提示词不够。

### F2（中）有效名称中的下划线被 Markdown 吞掉

证据：DB `preview_json.effective_name = 华东制造集团_事件跟踪表_工作日导出_09:15`；WebChat 渲染为 `华东制造集团<em>事件跟踪表</em>工作日导出_09:15`，下划线消失。DOM 确认存在 `<em>事件跟踪表</em>`。

根因：`apps/agent-runtime/src/muad_agent_runtime/application/schedule_draft_events.py::render_schedule_draft_preview` 把 `preview.effective_name` 原样拼进 Markdown 文本，未转义。

影响：用户看到的任务名与确认时实际采用的名称不一致；含成对下划线的名称都会被斜体化。确认链路使用的底层名称仍正确。

建议：预览正文按纯文本渲染，或对名称做 Markdown 转义。

### F3（中）模型第二段重复平台状态与确认口令

证据：模型消息重复“定时任务变更 · 待确认，尚未生效”“回复「确认」使其生效；回复「拒绝」放弃”，与 Runtime 预览重复。设计 2.4.5 要求模型“不重复平台状态和口令”。

根因：同 F1；`_next_step` 的提示未生效，模型仍按回执自由发挥。

### F4（低）过期确认的文案与草稿状态不一致

E-01 中确认已过去的 ONCE：平台拒绝且未创建任务（正确），但模型回复“草稿作废”，DB 仍为 `PENDING`（仅 `expires_at` 未到）。再次确认会重复同一错误。原始错误码 `SCHEDULE_NO_FUTURE_OCCURRENCE` 也进入用户正文。

建议：将“触发时刻已过”的草稿显式标记为不可用（或文案只说“不可确认”），并把错误映射为用户可读说明。

### 观察（不计失败）

- CRON 预览显示 `执行计划：CRON 15 9 * * 1-5 (Asia/Shanghai)`，保留表达式与首次触发时间，符合当前设计；如果产品要求中文不再出现 `CRON` 字样，需要再改词条。
- 模型对业务口径的说明是完整的（客户、窗口、列/页签、文件名、失败处理），没有丢失本次要求。

## 4. 已验证通过的关键行为

- Runtime 预览不含依赖、预算、完整执行 Prompt、工具 allowlist、路由 ID。
- `BOUND_IM` 显示“结果推送到你的企业微信”；显式 `NONE` 显示“结果保存在任务中心，不主动推送”。
- ONCE 只显示一次时间，并显示“仅执行一次”。
- UPDATE 只改时间时投递继承 `NONE`（Revision 2 实际为 NONE），预览只有执行计划差异。
- 改推送目标的预览显示“任务中心 → 你的企业微信”，拒绝后当前修订仍为 NONE。
- 确认回执的固定文案本身安全；Console 详情与调度历史的字段来源正确。
- 刷新聊天历史不产生重复 canonical 消息。

## 5. 测试痕迹与清理

| 项 | 值 |
|---|---|
| CRON 草稿 | `26177aec-4067-411c-bb6d-a5b3554a67d5` → `REJECTED` |
| ONCE 草稿 | `d9c62162-d85c-40db-b9f3-d9125158966a` → `CONFIRMED` |
| 时间变更 | `44c4bf66-9e30-4879-81bb-e459c11774ed` → `CONFIRMED`（Revision 2，NONE） |
| 推送变更 | `59b25786-3a18-40c9-9de3-d5d3dd3f5252` → `REJECTED` |
| 过期草稿 | `9d8224b2-e170-4d89-9849-ccbb3dff389a` → `REJECTED` |
| 标签验证草稿 | `923237ef-7db8-4ab3-9c4d-1af6e9bf60e1` → `CONFIRMED` |
| 过期复测草稿 | `3acea621-3ffb-46bc-ae99-e3529512f180` → `REJECTED` |
| 测试计划甲 | `f8057deb-9b8a-40f0-bd0b-30450b2c61a6` 已恢复并 `PAUSED`，保留可见 |
| 测试计划乙 | `9b36ffe7-3798-402f-9466-66497ce5b274` 已 `PAUSED`，保留可见 |

截图（本机 `/tmp/schedule-e2e/`）：

- `s02-cron-preview.png`：CRON 预览与模型第二段
- `s02-chat-history.png`：修复前的 NONE → PUSH 泄漏与拒绝回执
- `s02-history-blocked.png`：Console 调度历史“已完成 / 受阻 / 发送失败”
- `e01-expired-confirm.png`：修复前的过期 ONCE 确认

## 6. 修复复测（TASK-010）

修复内容与复测结果：

| 发现 | 修复 | 复测 |
|---|---|---|
| F1 裸枚举/ID/外部用户标识 | 草稿回执新增 `display` 中英文标签（状态/类型/模式/投递/会话/预算/预检/有效期）；工具说明与 `next_step` 要求只转述标签；确认/拒绝回执同样给本地化标签；投递目标列表增加安全 `display`，模型只转述 `display`，不输出 `label` | WebChat 第二段显示“待确认（尚未生效）”“新建 / 提醒”“仅任务中心（不推送）”“独立会话”“不消耗模型预算”“预检：通过”“预览有效期至 2026-12-13 12:00（Asia/Shanghai）”；确认回执显示“启用中”，不再出现 PENDING/REMINDER/NONE/SKIP_IF_RUNNING/PASSED/UTC/UUID；改推送目标的复测不再出现 `WECOM:` 或 `XuWen***` |
| F2 下划线被 Markdown 吞掉 | Runtime 转义 `*`/反引号；WebChat 行内解析不再把 `_` 当强调，并支持 `\_` 字面转义 | 新预览 `标签验证_一次性提醒_2026-12-31 15:00` 与历史消息中的 `事件跟踪表` 均按字面显示，无 `<em>`、无反斜杠 |
| F3 重复平台状态/确认口令 | `next_step` 允许用本地化标签说明状态，但禁止重复确认/拒绝指令 | 新草稿与确认回执均未再重复“回复「确认」…”模板 |
| F4 过期说明不准确 | `SCHEDULE_NO_FUTURE_OCCURRENCE` 提示改为“重新选择未来时间；不要输出错误码，也不要声称草稿已删除或作废” | 过期确认回复“触发时间已过…需要重新选择未来时间”，并明确“草稿本身仍在、未被删除”，无错误码 |

自动测试：`task finish TASK-010` 两条命令 PASS（`53 passed`、`18 passed`）。

## 7. 尚未覆盖的场景

| 场景 | 未覆盖部分 | 前置条件 |
|---|---|---|
| S-01 | WeCom 入口 + 本地 smoke-platform 已覆盖；缺 MSSW 四字段导出与拒绝路径 | 测试企微账号与 MSSW 权限 |
| S-02 | 本地 smoke-platform 的触发、文件、正文已覆盖；缺 MSSW/MSSP 报表核对 | 可核对的测试记录与平台账号 |
| S-03 | 本地 smoke-platform 执行/交付已覆盖；缺 MSSW/MSSP 三页签、24 列、家数与行数核对 | 可核对的测试记录与平台账号 |
| E-02 | 平台不可用/恢复与失败披露已覆盖；缺“工作区旧表不冒充本次结果”的具体业务脚本 | 可控平台拒绝访问 + 旧表夹具 |
| E-03 | 延迟/拒收/无回执/混合投递 | 可控通道与回执模拟 |

| B-03 | 29 次模型/28 次工具的生产案例与无权限账号 | 脱敏历史案例 fixture + 两种权限账号 |
| B-05 | 企微创建 + WebChat 改时间/换目标预览已覆盖；缺两个可区分目标的实际收件核对 | 两个入口与两个可区分目标 |

## 8. 结论

Runtime 的确定性预览、字段裁剪、ONCE/CRON 展示、结果目标、UPDATE 继承、Console 详情/历史，以及本轮补齐的状态本地化、名称渲染和过期文案均已按设计工作。测试计划按用户要求保留并暂停，未清除。剩余验收集中在真实触发、平台取数、通道投递和跨入口四类场景。

## 9. 企微 + 本地 smoke-platform 实测（2026-12-13 12:08–12:15）

### 环境与操作方式

| 项 | 值 |
|---|---|
| 本地平台 | `tools/fake-business-platform/services.sh start platform`，`mssw` 模式，`:18080`，`test-ak/test-sk` |
| 平台 key | `smoke_platform`（Console base URL `http://127.0.0.1:18080`） |
| 企微控制 | macOS AppleScript + System Events + 剪贴板粘贴，不使用企微 API |
| 截图 | `screencapture -x`，逐步读取确认 |
| 企微窗口 | `{0,40}`，`1800×1063`；当前布局输入框实际约 `{700,840}`，不是 `{500,965}` |
| 发送链路 | 激活企微 → 点击输入框 → `pbcopy` → `Cmd+V` → `Return` |

说明：`{500,965}` 在当前窗口布局下落在输入框下方；`{700,840}` 可稳定聚焦输入框。其余链路（activate、剪贴板、Cmd+V、Return、screencapture）与用户描述一致。

### 实测流程

1. **12:08 创建草稿**：在企微向 `fluxion测试 BOT` 发送“2026-12-13 12:14 调用 smoke-platform-sample 做一次 smoke 测试，结果发到当前企微会话”。
2. **企微预览**：模型第二段给出本地化表格（新建 / 技能计划、当前企微会话、不消耗模型预算、预检通过、待确认、预览有效期），Runtime 预览为“定时任务草稿 · 待确认，尚未生效 / 2026-12-13 12:14 / 仅执行一次 / 推送到当前会话 / 回复「确认」…”。无裸枚举、UUID、依赖或完整 Prompt。
3. **12:08 回复「确认」**：回执显示“已确认，定时任务已生效。状态：启用中；首次触发 2026-12-13 12:14；投递：推送到当前会话”，无调度 ID。
4. **12:14 真实触发**：Worker 执行 `smoke-platform-sample`；`task.task_execution` 为 `COMPLETED`，`result_json` 含 `ok=true`、`health.code=0`、`ping.code=0`、`targets.items=3`；`task.task_schedule` 转 `ENDED`。
5. **企微交付**：企微聊天收到 `smoke-platform-result.json`（399B）；`runtime.message_delivery` 为 `DELIVERED`，目标 `WECOM:…`。
6. **后台任务**：Console `/tasks` 出现执行记录 `32e918c7-ac33-41d7-b3ec-8be700b2cedf`，Skill 为 `smoke-platform-sample`，开始 12:14:05、完成 12:14:06。

### 结果

- WeCom 入口的预览、确认回执、真实触发、文件交付和后台任务记录均通过。
- `smoke-platform` 的健康检查、ping、targets 三步均返回并写入结果文件；文件位于 `.data/workspaces/default/…/outputs/32e918c7-…/attempt-1/smoke-platform-result.json`。
- 截图：`/tmp/wecom-e2e-typed.png`、`/tmp/wecom-e2e-response1.png`、`/tmp/wecom-e2e-confirm-receipt.png`、`/tmp/wecom-e2e-execution.png`。
- 观察：模型表格较长但字段本地化；“推送到当前会话”在企微语境下可读，若要求严格渠道表述可再改为“当前企微会话”。

## 10. 跨入口投递与失败披露（本地 smoke-platform，2026-12-13 12:20–12:43）

### B-04/B-05 跨入口投递继承

| 步骤 | 结果 |
|---|---|
| 企微创建 ONCE 草稿，显式“仅任务中心，不推送” | 预览显示“结果保存在任务中心，不主动推送”；确认回执显示“投递：结果保存在任务中心，不主动推送” |
| WebChat 只改时间到 2026-12-31 11:00 | 预览仍为 NONE，只有执行计划差异；Revision 2 实际 `delivery_intent=NONE`、`run_at=03:00Z` |
| WebChat 改为“推送到我的企业微信” | 预览显示“结果推送到你的企业微信”，无 `WECOM:`/外部用户 ID；拒绝后保持 Revision 2 NONE |
| 任务清理 | `cc76df74-eaa3-4014-84ed-b285f084a5f3` 已 `PAUSED`，保留可见 |

### E-02 本地等价：平台不可用与恢复

| 时间 | 操作 | 结果 |
|---|---|---|
| 12:33 | 停止 smoke-platform 后触发 `smoke-platform-sample` | 执行 `FAILED`，`SKILL_OUTPUT_CONTRACT_VIOLATION`；企微收到失败通知，没有伪造成功或替代结果；调度 `ENDED` |
| 12:37 | 恢复平台后 2 分钟触发同一技能 | 执行 `COMPLETED`，`result_json.ok=true`；`smoke-platform-result.json` 已投递到企微；调度 `ENDED` |
| 12:42 | 再次停止平台后 2 分钟触发 | 执行 `FAILED`；企微失败文案已本地化：“技能执行失败，且没有返回可核验的失败信息。请到任务中心查看详情或联系管理员。（错误码：SKILL_OUTPUT_CONTRACT_VIOLATION）” |
| 12:43 | 恢复平台 | `platform` 运行中，`:18080` 健康检查返回预期的 401（无会话） |

发现并修复：失败投递文案原先直接输出英文 `error_message` 和裸错误码（`SKILL_OUTPUT_CONTRACT_VIOLATION Skill exited non-zero...`）。已改为本地化说明 + 错误码；详细原文保留在任务中心。`tests/agent_worker/test_delivery_messages.py` 覆盖中英文与“不得出现原始英文错误”。

截图：

- `/tmp/wecom-b04-preview.png`：企微 NONE 草稿
- `/tmp/wecom-b04-confirmed.png`：企微 NONE 确认回执
- `/tmp/wecom-e02-failure.png`：首次失败通知（旧文案）
- `/tmp/wecom-e02-recovery.png`：恢复后成功文件
- `/tmp/wecom-e02-localized-failure.png`：本地化失败通知

说明：本轮按用户要求把触发时间设为 2 分钟后，均真实触发；未再使用远期时间。

## 11. 未绑定用户与 MSSP 零条/失败（本地 smoke-platform，2026-12-13 12:48–12:58）

### B-01 未绑定用户默认 NONE

| 项 | 值 |
|---|---|
| 测试用户 | `Smoke Unbound`（`smoke-unbound-20261213`，`a42dd92c-b40b-4164-9042-f3d403b5f419`） |
| 绑定 | 无 WECOM/WEBCHAT channel_identity |
| Token | Console Admin API 签发（`token_id 231e76ba-fe6c-4d9e-b6fc-544eb49079af`） |
| 入口 | `http://[::1]:5173/chat/2ebfbf9b-…`，独立 origin，避免复用 Jahan 的 CHAT 会话 |
| 预览 | “结果保存在任务中心，不主动推送” |
| 确认后 | `a6e12ab7-7f71-4177-8848-7df683327185` 创建，Revision 1 `delivery_intent=NONE`；随后 `PAUSED` |

结论：没有 IM 绑定时不会承诺“发到本会话”，默认就是任务中心。

### B-02 零条 vs 失败（fake MSSP）

| 任务 | 数据 | 结果 | 企微 |
|---|---|---|---|
| `d6bd0a8b-ee65-4724-91ca-927b7d299d2a` | 2101，2026-11-18，events-only | `COMPLETED`，`result_json.text` 为“安全事件总数：0；二级类型：无” | 收到“后台任务已完成…总数 0…” |
| `8f648ef0-7dcc-4b50-a50c-744dc31a2fb8` | 1001，`event_table` 注入 HTTP 503 | `FAILED`，`SKILL_EXECUTION_FAILED`，无 `result_json` | 收到“后台任务失败…原因：技能执行失败。请到任务中心查看详情。（错误码：SKILL_EXECUTION_FAILED）” |
| `13:12` 复测（1001） | `event_table` 503 | `FAILED`，`SKILL_EXECUTION_FAILED` | 收到“原因：技能执行失败：接口返回 HTTP 503。请稍后重试或联系管理员。（错误码：SKILL_EXECUTION_FAILED）” |

结论：真实零条显示为完成 + 0 条；平台不可用显示为失败，二者没有混用。用户反馈任务中心尚未开放，失败文案已改为“本地化原因 + 平台实际错误 + 可操作建议”，不再让用户去任务中心；错误码保留供支持排查。

### S-03 完整日报与附件（13:15）

- 任务 `fd82a98e-55a4-4142-be31-b8558197f7b4`，执行 `3fa69245-23e3-4236-b005-9c634c1eb355`：`COMPLETED`。
- 结果正文包含客户 1001、2026-11-18、5 条安全事件、威胁实体和附件名。
- 企微收到正文 + 两个附件（日报文本 1K、`安全事件及威胁实体封堵列表-20261118.xlsx` 7K），证明完整日报的文件交付链路可用。
- 该技能是本地 smoke 变体（两页签、简化字段），不是生产 24 列三页签模板；只用于验证执行、附件登记和投递。

### S-03 本地 MSSP 技能

- 直接运行 `daily-duty-report-mssp-local --company-id 1001 --events-only`：5 条事件，二级类型 `INTERNET_THREAT 3；UNDECLARED_THREAT 1；STRATEGY_OPTIMIZE 1`。
- 任务路径通过 `SKILL_PLAN` + argv 执行，结果正文经平台投递到企微；本轮使用 `--events-only`，未生成日报附件。
- 故障已用 `POST /__control/reset` 清理；1001 恢复为 5 条。

截图：`/tmp/wecom-mssp-results.png`（12:55 零条完成 + 12:57 失败）。

### S-01 企微拒绝路径（未完成，需复测）

13:17 在企微创建 `smoke-platform-sample` 草稿（`e305c104-20a8-4a6a-a6cc-c7223235fe5d`，NONE），13:18 回复“拒绝”。观察窗口内草稿仍为 `PENDING`，没有创建任务；最新 Run 只调用了 `draft_schedule`，没有 `reject_schedule_draft`。不能确认是投递/门禁绑定问题还是模型未触发拒绝，需要单独复测；WebChat 拒绝路径已通过。

### 失败文案补充平台错误

用户反馈任务中心尚未对用户开放，旧文案“请到任务中心查看详情”不可用。13:12 复测（1001，`event_table` 503）显示：

```text
后台任务失败：华东制造集团事件统计_2026-12-13 13:12
原因：技能执行失败：接口返回 HTTP 503。请稍后重试或联系管理员。（错误码：SKILL_EXECUTION_FAILED）
```

新文案带出平台实际错误、保留错误码、不再指向任务中心。历史消息中的旧文案不会改写。

### S-03 完整日报（13:15）

任务 `fd82a98e-55a4-4142-be31-b8558197f7b4` 执行 `COMPLETED`；企微收到日报正文 + 两个附件（日报文本 1K、`安全事件及威胁实体封堵列表-20261118.xlsx` 7K）。本地 smoke 技能是简化版，不代表生产 24 列三页签模板。

## 12. 三个点残留：OpenClaw 对照与最终修复

OpenClaw 的“三个点”是聊天 UI 的临时 presence 行：

- `ui/src/pages/chat/components/chat-transcript-projection.ts` 只在 `props.typingActors?.length > 0` 时追加 `presence:typing` 虚拟行；
- run 结束后 typingActors 为空，整行从投影中消失，不存在“回复完了还留着三个点”。

WeCom 没有等价的临时 presence 行：进度气泡是真实消息，只能在原消息流上收尾/替换。最终修复：

- `apps/im-connector/src/muad_im_connector/channels/wecom/adapter.py` 记录 `(bot_id, reply_ref) → stream_id`；
- 收尾正文和命令回执写回同一条 stream（`finish=True`），不再 `reply_text` 新开 stream；
- `ReplySession.reply_once` 同样使用会话的 stream id。

实测 `/tmp/wecom-progress-fixed3.png`：13:59 和 14:09 的消息都只显示“收到。”，没有“思考中 · 已执行”残留。测试：`test_message_delivery.py` 14 passed，`test_wecom_adapter.py` 24 passed。

## 13. 剩余场景复测（2026-12-13 14:18–14:26）

### S-01 企微拒绝

- 14:24 在企微创建 `smoke-platform-sample` 草稿 `c7809e73-a993-4ef3-ad56-1664e532bd1d`（NONE）；
- 14:25 回复“拒绝”，草稿转 `REJECTED`，企微回执“已拒绝该定时任务预览，未创建或修改定时任务”；
- `task.task_schedule` 新增 0 条。WebChat 与企微拒绝路径均通过。

### E-03 发送失败/恢复

- 停掉 `im-connector` 后，14:18 任务 `e9a6cc6b-6077-4f75-bbd2-1d7c1ab20b73` 仍 `COMPLETED`（`ok=true`）；
- 结果投递 `runtime.message_delivery` 为 `UNKNOWN`，没有伪造成 `DELIVERED`；
- 恢复 connector 后未自动重发（避免重复投递），业务结论未被改写；
- 该结果可在任务中心恢复后人工重发/查看。

### 回复时区

- 旧消息 `投递复测4` 的 UTC 来自模型复述 shell `date` 输出，不是平台格式化；
- 系统提示已加“不得把 UTC 作为用户可见完成时间，必须转成执行时区”；
- 新消息“现在几点”企微回复“现在是 2026-12-13（周日）14:25:55，时区 Asia/Shanghai（东八区）”，无 UTC。
