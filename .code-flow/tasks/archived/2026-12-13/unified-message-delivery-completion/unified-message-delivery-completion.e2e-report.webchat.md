# WebChat 端到端验证记录（2026-12-14）

- 入口：`http://localhost:5173/chat/2ebfbf9b-d7fd-46e9-be91-a867c4fb5494`
- 环境：本机真实前端构建、Runtime/Worker/Gateway/Connector、真实 PostgreSQL/Redis、fake business platform `:18080`
- 时区：Asia/Shanghai
- 执行方式：Kimi WebBridge 控制真实 Chrome；真实输入 Prompt、真实下载、真实页面刷新
- 用例来源：[unified-message-delivery-completion.scenarios.md](unified-message-delivery-completion.scenarios.md)

## 三类主场景覆盖

| 类型 | 本次用到的 Prompt | 结果 |
|---|---|---|
| 即时任务 | P-04 资产 CSV；P-02 后台批量（`trigger_type=IMMEDIATE`） | 文件出现在会话/任务中心，可下载 |
| 后台任务 | P-02 ASYNC/BATCH，Run 收尾后完成 | 3 个子任务 1 失败，4 个文件可取 |
| 定时任务 | 一次性 00:12，NONE 交付 | 到点执行成功，1 个 CSV 1200 行，只进任务中心 |

## 结果总览

| 场景 | 结果 | 关键证据 |
|---|---|---|
| S-05 / 网页文件卡片、下载、刷新 | 通过 | CSV 1200 行，1 张卡片，下载 200，刷新后仍 1 张 |
| S-03 / 网页后台任务 + 多文件 + 部分失败 | 部分通过 | 任务中心 3 项 1 失败，4 个文件可取；未读计数未在打开前截取 |
| S-04 / 任务中心批量下载 | 通过 | “下载全部” 4 个文件全部 200，JSON/CSV 类型正确 |
| E-04 / 下载中断后重试 | 通过 | 断网请求未完成；恢复后原卡片重试 200 zip，版本不变 |
| S-05 / 同轮先出文件、后出最终正文 | 通过 | zip 卡片在“正在执行任务”期间出现，随后才出最终正文 |
| S-05 / 失败结果可见 | 通过 | `UAT_ALWAYS_FAIL`、`retryable=true`、stderr 原文可见 |
| B-05 / 跨会话与错版本取件 | 通过 | 正确会话+版本 200；换会话 404；错 checksum 404 |
| S-03 / 草稿预览、拒绝、确认 | 通过 | 预览一次；拒绝后 0 个 Schedule；确认后 1 个 ACTIVE PUSH WECOM 定时任务 |
| S-02/S-03 / 人工提问与回答 | 通过 | 提问一次，给出 1001/9001 选项；回答 1001 后继续执行并返回结果 |
| S-01 / 定时任务 + 文件（NONE） | 通过 | 00:12 到点执行成功，1 个 CSV，1200 行；“仅保存在任务中”，outbox/task_delivery 均为 0 |
| 后台任务类型文案 | 通过（修复后复测） | 问“这个后台任务是什么类型”，助手回答“批量任务”，不再显示内部枚举 `BATCH` |

## 详细记录

### 1. 网页文件交付、下载、刷新

Prompt：

```text
用 mssp-asset-query-local 查客户 9001 的全部资产并导出 CSV，把 CSV 发给我。
```

会话：`d73fd7a2-b69d-47c5-891d-9cea072283fc`

观察：

- 助手回复“已查询并导出，CSV 文件已发送到本会话”。
- 会话出现 1 张附件卡：`asset-query-9001-20261213T155207Z.csv`，`text/csv · 171.9 KB`，`data-available=true`。
- 点击下载：真实请求
  `/api/v1/webchat/artifacts/8013e1fc-.../content?conversation_id=d73...&checksum=sha256:41a574...`
  返回 `200`、`text/csv`。
- 响应体 175,972 字节，1201 行（1 行表头 + 1200 条资产），首行 `10.60.0.1`，末行 `10.60.4.184`。
- 刷新页面后仍只有 1 张卡片，未重复、未消失。
- 数据库：该会话只有 1 条 `ARTIFACT_CREATED`；对应 Run 的 `runtime.message_delivery` 为 0 行，未走外部推送。

截图：`evidence/webchat/02-csv-card.png`

### 2. 网页后台任务、多文件与部分失败

Prompt：

```text
用 fake-platform-async-batch 后台生成华东、华南、华北三个区域的报表，每个区域生成 JSON 和 CSV；把华南设为失败目标，生成完把成功的文件发给我。
```

确认语：`确认，按此参数提交`

会话：`54d7a2de-5239-4ef8-a602-202f930cfeca`

任务：`76a24979-2eb8-4e11-a810-cafa11c3143c`

观察：

- Agent 先给出计划并请求确认；确认后返回“任务已提交，正在后台运行”。
- 任务中心 → 后台任务：`fake-platform-async-batch`，`3 项中 1 项失败`，`含产物`，3/3 子任务结束。
- 详情：华东、华北各 2 个文件；华南失败，错误摘要为“Skill exited non-zero without a failure envelope...”；共 4 个文件可下载。
- 任务中心页面可下载 `report-target.json` / `report-target.csv`（两个成功区域各一套）。
- 数据库：该任务 `task.message_outbox` 0 行、`task.task_delivery` 为 `PUSH/SENT`，说明网页任务走站内入箱，没有外部 outbox。
- 通知表存在 `RUN_WAITING_INPUT`、`RUN_COMPLETED`、`TASK_RESULT` 三类站内通知；打开任务中心后 `read_at` 被置位。
- 详情页“下载全部”：4 个请求全部 `200`，2 个 `application/json`、2 个 `text/csv`。

未完成：没有在打开任务中心之前截取未读数，因此“未读 +1”只按通知行存在和 read_at 说明，不宣称严格验证。

截图：`evidence/webchat/03-background-task-detail.png`

### 3. 同轮先出文件、后出最终正文

会话：`7afa13b5-a18a-4c35-966c-ac97b46c740a`

操作：

1. 先发 `导出刚才那次失败的运行记录，把 zip 直接发给我。`
2. 因本会话没有失败 Run，Agent 返回 `EXPORT_TARGET_REQUIRED`。
3. 再发 `用 uat-fail-retryable 运行一次，我要看失败结果。`

观察：

- 在页面仍显示“正在执行任务”时，会话已经出现 zip 卡片：
  `run-9ea9bac1-4069-4fa7-98b1-5f42c6ad5ea2-succeeded.zip`，`application/zip · 15.9 KB`。
- 随后才出现最终正文，说明最终正文中的失败结果和文件是分开到达的。
- 最终正文包含：`FAILED`、`exit_code=1`、`UAT_ALWAYS_FAIL`、`retryable=true`、stderr 原文。
- 文件卡片只有 1 张；下载返回 `200`、`application/zip`；刷新后仍 1 张。
- 文件名中的 `succeeded` 是 Run 级状态，不是 Skill 调用状态；正文已解释。

下载中断验证：

- 先将浏览器网络置为 offline，点击 zip 下载；请求停留在未完成状态。
- 恢复网络后，不对原卡片做任何修改，直接再次点击下载：新请求 `200 application/zip`。
- 文件卡片仍只有 1 张，版本/checksum 不变。

截图：`evidence/webchat/01-zip-and-failure.png`

### 4. 跨会话与错版本取件

对 zip 产物 `f9a16a57-e9aa-4b19-9568-1294431d397e` 在页面上下文发起真实带鉴权请求：

| 请求 | 结果 |
|---|---|
| 正确会话 `7afa...` + 正确 checksum | `200 application/zip` |
| 换到另一个会话 `d73...` + 正确 checksum | `404 application/json` |
| 正确会话 + 全 0 的 checksum | `404 application/json` |

说明：取件按会话发布事实和发布版本校验，换会话或错版本不会泄露文件。

### 5. 草稿预览、拒绝与确认

Prompt：`每天 9:00 生成客户 1001 前一天的值守日报，并推送到企微。`

观察：

- 第一次生成 `定时任务草稿 · 待确认`，内容包含 CRON `0 9 * * *`、Asia/Shanghai、首次触发、企微投递。
- 回复「拒绝」：助手明确“未创建或修改任何定时任务”；数据库该名称 Schedule 数量为 0。
- 再次生成草稿并回复「确认」：助手回复“已确认，定时任务已生效”。
- 数据库：`task.task_schedule` 1 条，`status=ACTIVE`，`delivery_intent=PUSH`，`cron_expr=0 9 * * *`，`timezone=Asia/Shanghai`；目标路由为 `WECOM` 且 `ACTIVE`。
- 定时任务真正在 09:00 的触发和文件交付尚未到点，未验证。

截图：`evidence/webchat/04-draft-confirmed.png`

### 6. 人工提问与回答

Prompt：`查一下客户的资产明细。`

观察：

- 助手只问一次：“要查哪个客户的资产明细？请给客户名称或客户 ID”，并列出 `1001`、`9001` 两个选项。
- 回答 `1001` 后继续执行，返回华东制造集团 4 条资产明细。
- 没有再次弹出同一个问题；最终结果只返回一次。

截图：`evidence/webchat/05-human-question.png`

### 7. 定时任务 + 文件（不推送）

Prompt：

```text
创建一个一次性定时任务，在 2026-12-14 00:12（Asia/Shanghai）执行。任务内容：用 mssp-asset-query-local 导出客户 9001 的全部资产 CSV，只保存到任务中心，不要推送企微。
```

观察：

- 生成一次性草稿：`2026-12-14 00:12 (Asia/Shanghai)，仅执行一次；结果保存在任务中心，不主动推送`。
- 回复「确认」后生效。
- 00:12 到点，任务中心 → 定时任务出现 `客户9001资产CSV导出（一次性）`，状态 `已结束/已完成`，最近一次成功，用时 9 秒，1 个文件。
- 任务详情：结果发送到“仅保存在任务中”；运行结果 `returned=1200`、`truncated=false`、`incomplete=false`；文件 `asset-query-9001-20261213T161209Z.csv`，1200 行，171.9 KB。
- 数据库：执行 `trigger_type=SCHEDULED`、`status=COMPLETED`；`task.message_outbox` 0 行、`task.task_delivery` 0 行；产物为 `OUTPUT`，checksum 与任务详情一致。
- 说明：这是定时任务的 NONE 分支，验证“文件只进任务中心、不外发”；PUSH 分支仍留到企微验证。

截图：`evidence/webchat/06-scheduled-task-detail.png`

### 8. 后台任务类型文案（修复后复测）

首次实测：Agent 在回复里直接写 `BATCH 并行`，用户看不懂内部枚举。

修复：`get_task` / `list_tasks` 的模型可见摘要不再返回原始 `task_type`，改为本地化 `task_type_label`（批量任务 / Batch task），文案来自 `config/api-messages.yaml` 的 `activity_messages.fixed`。

复测 Prompt：`刚才这个后台任务在系统里是什么类型？只回答类型名称。`

观察：

- 助手回答：`批量任务`。
- 不再出现 `BATCH`、`ASYNC`、`DETACH` 等内部枚举。

截图：`evidence/webchat/07-task-type-label-fixed.png`

## 发现

- 用“在 2026-12-14 00:09 执行一次……”描述时，Agent 把它当成立即执行，未创建定时任务；改成“创建一个一次性定时任务，在……”后才进入草稿确认。属于自然语言意图识别问题，交付链路本身正常，后续可单独评估是否需要加提示词约束。
- 新会话不继承旧会话正文：这是现有设计（历史按会话读，跨会话只注入用户记忆），不是投递缺陷；对应用例应改为“同会话续聊”或“先保存记忆再开新会话”。
- 后台任务结果不会注入聊天正文，文件在任务中心详情里；这与现有“后台任务只进任务中心”的产品语义一致。
- 导出 zip 的文件名是 Run 级 `succeeded`，但正文已说明 Skill 调用失败；标题可能让用户误以为整个 Run 成功，建议后续文案优化（非本次阻断）。

## 未验证 / 待补

- 网页历史分页边界、加载更早消息后的附件去重（B-05 的分页部分）。
- 旧版本失效提示（E-04 的另一半）。
- 任务概览失败计数、执行报告导出（S-04）。
- 定时任务的 PUSH 分支和企微收件（S-01；本次只验证 NONE 分支的到点执行与文件）。
- 人工提问的过期/取消分支（本次只验证正常回答继续）。
- 未读计数在打开任务中心前的严格截取。
- 企微相关场景，按用户要求后续单独验证。

## 结论

WebChat 主链路可用：文件能出现在会话、能下载、刷新不重复；后台任务能完成并保留多文件；部分失败可见；同轮文件先于最终正文到达；跨会话/错版本取件被拒绝；后台任务类型不再暴露内部枚举。

本次不宣称 WebChat 全部场景通过；上面“未验证”部分仍需补测。
