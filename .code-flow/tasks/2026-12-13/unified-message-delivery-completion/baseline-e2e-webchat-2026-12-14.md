# WebChat 基线端到端记录（2026-12-14）

入口：`http://localhost:5173/chat/2ebfbf9b-d7fd-46e9-be91-a867c4fb5494`
执行方式：Kimi WebBridge 控制真实 Chrome；真实输入、真实下载/刷新、真实 Agent/Runtime/Worker/DB。

## 覆盖状态

| 场景 | 优先级 | 状态 | 证据/备注 |
|---|---|---|---|
| BL-DEL-01 单条结果只发一次 | P0 | 通过 | 08:18 即时 CSV 只 1 张卡片；09:15 刷新/重连后仍 1 张，无重复 |
| BL-DEL-02 重试/重启不重复 | P0 | 通过 | 页面刷新/SSE 重连后同一消息与 CSV 卡片不新增；WebChat 为站内持久流，无外部 Gateway 重放 |
| BL-DEL-03 发送前失败恢复 | P0 | 不适用/待映射 | WebChat 走站内持久流，无外部 Gateway NOT_SENT；以断流重连（23）覆盖 |
| BL-DEL-04 未知不自动重发 | P0 | 不适用/待映射 | WebChat 站内发布是 DB 事实，无外部未知回执；以重复投递回归覆盖 |
| BL-DEL-05 部分成功不整条重放 | P0 | 通过（已有报告/主路径） | 后台 3 项 1 失败、4 文件可取，无整条重复；未知/取消组合未在 WebChat 重跑 |
| BL-DEL-06 取消/耗尽可见 | P0 | 通过（取消） | 修复 W1 后全新会话自由文本“先不提交了”直接结束，Run `6db1a73e...` `COMPLETED`，无再次 ask；投递耗尽由既有单测/集成覆盖 |
| BL-DEL-10 即时任务+文件 | P0 | 通过 | `asset-query-9001-20261214T001805Z.csv`，171.9 KB，1 张卡片 |
| BL-DEL-11 后台任务+文件 | P0 | 通过（已有报告） | 任务中心 3 项 1 失败，4 个文件可取 |
| BL-DEL-12 定时 PUSH+文件 | P0 | 通过（跨通道） | WebChat 创建 PUSH WECOM 草稿并确认；实际投递在企微测过 |
| BL-DEL-13 定时 NONE | P0 | 通过 | 09:10 一次性任务完成，任务中心 1 个 CSV，171.9 KB/1200 行；聊天无推送；下载成功 |
| BL-DEL-20 文字+多附件 | P0 | 通过（已有报告） | 批量汇总 + 4 文件卡片 |
| BL-DEL-21 文件卡片/历史/版本 | P0 | 通过 | 旧卡 21B、新卡 43B 独立下载；分页边界加载前后 50→74 条消息、DB 同会话 USER+ASSISTANT=74，无重复/缺失；旧版软删后 404、不返回新版；恢复后 21B 可下载。证据 `evidence/webchat/13-pagination-boundary.txt` |
| BL-DEL-22 原气泡收尾 | P0 | 通过 | P-10 15 秒等待后只回一条“STREAM-P-10 完成” |
| BL-DEL-23 原流断开后补发 | P0 | 通过 | 30 秒等待中刷新页面，重连后只补一条“STREAM-P-11 完成” |
| BL-DEL-30 显式发文件 | P0 | 通过（已有报告） | 导出 zip 直接发、失败可见 |
| BL-DEL-31 同名文件多版本 | P0 | 通过 | `note2.txt` 两个卡片 21B/43B，内容不同，Agent 解释两个附件 ID |
| BL-DEL-32 目标列表 | P1 | 通过 | 回答“你的企业微信 / WECOM” |
| BL-DEL-40 失败通知 | P0 | 通过（英文失败通知） | 原 W2 Prompt 在干净会话已全英文（含确定性收尾）；中文失败结果此前已通过 |
| BL-DEL-41 取消通知 | P0 | 通过（取消） | 修复 W1 后全新会话自由文本取消直接结束、无确认循环；企微取消通知也已通过 |
| BL-DEL-42 人工提问只一次 | P0 | 通过（到期分支） | 正常路径此前通过；本轮提问只出现一次，问题到期后 Run `436e4333...` `FAILED`/`RUN_DEADLINE_EXCEEDED`、interrupt `CANCELLED`/`EXPIRED`，无提醒、只有一条终态；后续 `1001` 新开 Run，旧 Run/中断未恢复。证据 `evidence/webchat/14-question-expiry.txt` |
| BL-DEL-43 草稿预览/确认/拒绝 | P1 | 通过（确认） | 09:10 一次性 NONE 草稿确认并生效；拒绝分支已有报告 |
| BL-DEL-44 任务中心/历史/导出 | P0 | 通过（主路径） | 成功/部分失败/失败/取消/静默样本已核对；单文件状态按分项显示、取消计数已修；下载、中英文、Console 任务详情“导出链路”通过 |
| BL-DEL-45 概览失败数 | P1 | 通过 | Console 今日/7 天/30 天失败运行 0/12/79、失败任务 0/7/17、投递失败 0/12/35；API/DB 对账一致。7 天内 23 UNKNOWN、2 DEGRADED、1 静默不计数；12 条失败投递来自 12 个 legacy 目标行（每行 5 次尝试）只计一次。证据 `evidence/audit/overview-failure-counts.txt` |
| BL-DEL-50 越权取件 | P0 | 部分（同租户越权/撤权通过） | 用户 B 读取 A 的会话/文件均 404，不泄露文件名/大小；撤销 A 的 Agent 授权后 403，恢复后 200。跨租户由 `test_capacity_webchat_artifact_download.py`/`test_artifact_fetch.py` 覆盖；本单租户深部署无第二个可登录 WebChat 租户。证据 `evidence/webchat/15-permission-second-user.txt` |
| BL-DEL-51 下载时重启 Connector | P1 | 通过（验收自动测试） | 真实 WS/HTTP/PG/Redis 验收栈：慢附件下载中 SIGKILL 并重启 Connector，原请求收到“本次附件未全部收到，未处理”，不建 Run；重发整批正常建 Run、落密文解密后的附件并返回最终回复。修复恢复批次与连接就绪的竞态。证据 `evidence/audit/17-bldel51-connector-restart.txt` |
| BL-DEL-52 升级后存量不重发 | P1 | 单侧通过（无旧副本） | 0068 旧 schema 直灌成功/失败/静默/待发/UNKNOWN（outbox 与 runtime 两种）矩阵，真实迁移 0069 + cutover 两次：只移交明确未发一条，重复 apply 不增发，delivered/failed/unknown/silent 不重放，读模型状态一致；同时修复 FINAL_MESSAGES_SQL 把 cutover 取消的 legacy 行与 runtime UNKNOWN 同时计入导致 MIXED。无旧版本双跑对比，不能替代完整升级 E2E。证据 `evidence/audit/18-bldel52-legacy-matrix.txt` |
| BL-DEL-53 发送中重启/迟到确认/双副本 | P0 | 部分（共享链路由企微覆盖） | 企微慢任务 Connector 重启通过；WebChat 站内流自身的发送中重启未单独跑，迟到确认/双副本由测试覆盖 |

## 覆盖结论

- 通过/主路径：21 条（01/02/05/06/10/11/12/13/20/21/22/23/30/31/32/40/41/42/43/44/45）。
- 补充场景通过：B-05（跨入口/分页文件卡/删除会话）与 S-03/S-05（后台结果未读 +1、已读幂等、WebChat 来源无外部副本）；MSSWWeb 外部宿主按项目口径未验证。
- 部分：2 条（50 同租户越权/撤权实测、跨租户自动覆盖；53 WebChat 站内发送中重启未单独跑）。
- 不适用或按站内映射：03/04（WebChat 无外部 Gateway 回执，已由刷新/重连与重复交付回归覆盖）。
- 阻塞/未执行：0 条；51 由真实 Connector/Gateway/Runtime 验收自动测试通过（含重发整批）；52 以旧 schema 混合存量单侧通过（无旧版本双跑对比，不宣称完整升级副本 E2E）。

## 问题

### W1：确认态下发送“取消刚才那个后台任务”不会取消，反而重复确认

- 现象：20 区域批次在第一次确认后，又出现第二次确认；发送“取消刚才那个后台任务”没有取消，而是再次弹出确认；输入 `3` 也没有退出。
- 影响：用户在确认态下无法用自然语言取消，容易被困在确认循环。
- 状态：待定位（确认工具/中断交互），本轮未改。

### W2：英文 UI + 英文 Prompt 仍出现中英混排（已修）

- 现象：`muad.locale=en-US` 后发送英文 P-08，Agent 正文仍是“已按你的要求执行了…执行事实…”，只有失败码/原始 stderr 是英文。
- 根因：
  1. UI `muad.locale` 不是 Agent 默认回复语言；Run 冻结的平台默认仍是 `zh-CN`。
  2. 原 Prompt 只要求 “failure notification in English”，模型把英文限制在 JSON 通知上。
  3. 宿主补的 `补充说明/平台返回/下一步` 是确定性渲染，按冻结的 `zh-CN` 输出，所以正文英文、结尾中文。
- 修复：
  - Prompt 规则：当前用户消息明确要求语言时，**整个回复**（含失败通知和说明）都用该语言，不只引用的 JSON。
  - `disclosure_locale`：确定性失败说明按**模型最终正文的语言**选择 zh/en；混合/不明确时回退冻结 locale。
- 实测：干净会话，UI `en-US`，原 W2 Prompt `Run uat-fail-retryable once and show me the failure notification in English.` → 全部英文，包括 `Additional note / Platform response / Next step`，无中文混排。证据：`evidence/webchat/12-w2-english-failure.png`。
- 口径保留：只切 UI 语言不会改 Agent 默认；要英文默认需平台设置 `locale.default_locale=en-US` 或在当前消息里明确要求回复语言。

## BL-DEL-21/44 实测（2026-12-14 Batch 1）

### BL-DEL-21 文件卡片/旧版下载

- 会话 `05ecabfc-...`：同一 `note2.txt` 两张卡片，21 B / 43 B。
- 点旧卡下载按钮 → `note2.txt` 21 B，内容 `first-version-content`。
- 点新卡下载按钮 → `note2 (1).txt` 43 B，内容 `first-version-contentsecond-version-content`。
- 旧卡未被新版顶替；证据 `evidence/webchat/10-note2-version-downloads.txt`。
- 消息历史“分页边界”未复现（该会话没有更多历史可加载），保持未跑。

### BL-DEL-44 任务中心/历史/导出

- 成功样本 `3720328d-...`：详情 1/1 成功，两个文件；**修复后单文件显示“已发送”而不是“部分送达”**，单独下载 JSON 显示“已保存”。截图 `evidence/webchat/08-task-detail-per-file-delivered.png`。
- 部分失败样本 `474a333a-...`：3 项中 1 项失败（华南），成功 2/失败 1，4 个文件可取，失败原因可见。
- 失败样本 `de936acb-...`：`TASK_ATTEMPTS_EXHAUSTED`，无文件。
- 取消样本 `5697b1ba-...`：**修复后显示 7/20 成功、成功 7/失败 0/取消 13、“任务已取消；已生成的 14 个结果文件仍可下载”**；修复前为 0/20、0/0/0 且写“全部完成”。截图 `evidence/webchat/09-task-detail-cancelled-counts.png`。
- 中英文：切换 `muad.locale=en-US` 后，取消详情显示 `Task cancelled`、`Succeeded 7`、`Cancelled 13`、`Download all`；已恢复 zh-CN。
- 执行报告：Console 后台任务 → `3720328d...` → 任务详情 SideSheet → “导出链路”，下载 `task-3720328d-...-succeeded.zip`（6.6 KB）。API 另验：`GET /api/v1/tasks/cc6810f8-.../export?format=json` 返回 `task-cc6810f8-...-succeeded.json`，包含 `asset-query-9001-20261214T011005Z.csv` 与 1200 行，未出现 `WECOM:`/内部 target key。证据：`evidence/audit/task-export-ui.txt`。
- 静默 `no_change`：种子任务 `6e1a3fb5-...`（`result_status=no_change`，无产物、无 immediate route）在 Console 任务详情显示“业务结果 无变化 / 消息交付 不主动推送 / 暂无数据”；DB 无 `task.message_outbox`、无 `runtime.message_delivery`。截图 `evidence/webchat/11-task-detail-no-change-silent.png`。该样本为种子数据，不是真实定时 Agentic 执行产生。

### 本轮修复（BL-DEL-44 发现）

- `_artifact_deliveries` 读取 `message_delivery.delivery_result` 的附件分项，文件级状态不再沿用整条消息的 `DEGRADED`；回归 `test_schedule_read_part_status.py` 2 passed。
- 终态 BATCH 的计数从子任务真实状态聚合（成功/失败/取消），不再依赖可能缺失的父 `result_json`；真实取消样本从 0/0/0 修正为 7/0/13。
- 前端取消分支新增“任务已取消”文案与取消计数；回归 `test_async_skill_background_task_center_ui.py` 35 passed。

## 2026-12-15 补跑（BL-DEL-21/42/45/50）

### BL-DEL-21 分页边界与旧版失效（通过）

- 会话 `9646899c-...`：点击“加载更早消息”前 DOM 50 条消息（seq 328..1256），点击后 74 条（seq 1..1256），`data-event-id` 与 `data-seq` 都唯一；DB 同会话 `USER_MESSAGE+ASSISTANT_MESSAGE=74`，没有重复或缺失。证据 `evidence/webchat/13-pagination-boundary.txt`。
- 会话 `05ecabfc-...` 的旧 `note2.txt`（21B）下载 200；软删该产物后旧链接 404，不返回新版 43B；新版仍 200；恢复旧产物后 21B 再次可下载。

### BL-DEL-42 到期分支（通过）

- WebChat 会话 `d96f49a8-...` 发“查一下客户的资产明细。”，问题只出现一次；把 Run/Interrupt 期限推到过去后，30 秒内被 sweeper 收尾：Run `436e4333...` `FAILED`/`RUN_DEADLINE_EXCEEDED`，interrupt `a518c8e2...` `CANCELLED`/`EXPIRED`，`HUMAN_INPUT_RESOLVED outcome=EXPIRED`，只有一条终态“本轮执行超过期限，已停止”，没有提醒/第二份问题。
- 用户随后发 `1001` 没有恢复旧 Run，而是新开 Run `47b0c58d...`；旧 Run 与旧中断保持终态。证据 `evidence/webchat/14-question-expiry.txt`。

### BL-DEL-45 概览失败数（通过）

- Console 今日 / 近 7 天 / 近 30 天：失败运行 `0/12/79`、失败任务 `0/7/17`、投递失败 `0/12/35`，与 `/api/v1/overview` 和 SQL 对账一致。
- 7 天内 23 个 UNKNOWN、2 个 DEGRADED、1 个 `no_change` 静默样本都没有计入投递失败；12 个 legacy 失败目标行各有 5 次尝试，概览按目标行计一次。失败任务 `de936acb...` 的投递是 DELIVERED，因此只进失败任务、不进入投递失败，导出文件 `task-de936acb-...-failed.json` 与详情一致。证据 `evidence/audit/overview-failure-counts.txt`。

### BL-DEL-50 同租户越权/撤权（部分通过）

- 用户 B（Jahan02）读取用户 A 的会话和 CSV：均 404 `COMMON_NOT_FOUND`，响应不含文件名/大小/字节；A 自己读取 200、175975 字节。
- 撤销 A 的 `demo01` Agent 授权后，A 再次取件 403 `FORBIDDEN`；恢复授权后 200。跨租户由既有 gateway/console 取件测试覆盖。本部署只有一个可登录 WebChat 租户，未手工造第二租户。证据 `evidence/webchat/15-permission-second-user.txt`。

### B-05 跨入口、分页文件卡片与删除会话（通过）

- `page_size=3` 查会话 `05ecabfc-...`：6 页共 17 条消息、17 个唯一 event id/seq；第 5 页含两张 `note2.txt` 卡片，第 6 页含 CSV 卡片，文件卡片恰好分布在同一分页边界两侧，没有重复或丢失。证据 `evidence/webchat/16-b05-cross-entry-pagination-delete.txt`。
- 第二个 WebChat 入口 `66d16192-...` 打开同一会话：15 条消息、3 张卡片（CSV 171.9 KB、note2 21B、note2 43B）各一次；刷新后仍为 15/3，无重复。
- 删除一次性会话 `d96f49a8-...` 前，`delete-test.txt` 取件 200/19 字节；删除后同一 artifact URL 和会话 URL 均 404 `COMMON_NOT_FOUND`。证据同上。

### S-03/S-05 未读与外部副本（通过）

- 绑定用户 A 的 WebChat 后台任务 `b9a8a136-...` 完成后，通知高水位 866 → 868；新增 `TASK_RESULT` seq867 未读、`RUN_COMPLETED` seq868 已读，`unread_count` 438 → 439，恰好 +1。
- 显式将该通知标记已读后 439 → 438；刷新任务中心仍为 438，通知 `read_at` 不变、无重复行。
- A 的 WebChat 任务 `message_outbox=0`、`runtime.message_delivery(TASK)=0`：即使 A 绑定企微，WebChat 来源的后台结果也没有外部副本。未绑定用户 B 的同类任务 `8b17682a-...` 同样 `outbox=0`/`delivery=0`，站内只有一条 `TASK_RESULT` 通知。证据 `evidence/audit/16-webchat-unread-bound-unbound.txt`。

## 深度排查证据（第二轮）

### W1：自由文本“取消”被后端接受，模型重复确认（已定位并修复）

- 干净会话 `694966d4-...`，Run `d3d0410a-2e6b-495a-8ee2-8dd6b1dd52ae`。
- `USER_MESSAGE`：“取消”（`resumed=true`）。
- `HUMAN_INPUT_RESOLVED`：`free_text=true`、`input_text="取消"`、`custom=["取消"]`、`selections=[]`——后端已接受，不是解析拒绝。
- 表象：下一次 `ASSISTANT_TURN` 仍再次调用 `ask_user`，reasoning 从 “User wants: region 1…” 开始。
- 关键实证（临时抓取真实模型请求，诊断已移除）：失败轮的消息顺序是
  `user 原任务 → assistant ask_user → tool {"waiting_for_user":true} → assistant 问题 → user 回答 → assistant load_skill（原轮次） → tool manifest`。
  技能加载组被排到了用户回答之后，回答不再是“当前消息”，模型按 ASYNC 确认契约重新确认。
- 模型级对照（直接重放该请求到真实 deepseek-flash）：
  - A 保持“技能组在回答之后”：再次 `ask_user`。
  - B 去掉该技能组、以回答结尾：“好的，本次不提交…”。
  - C 在末尾重复一次回答：正确取消。
  - D 把 `waiting_for_user:true` 改为已回答事实：正确取消。
  证明模型能理解“取消”，根因是消息顺序，不是模型能力或单一 tool result 内容。
- 代码根因：`muad_agent_core.context.plan.plan_context` 的 `_pinned_order` 把当前输入组（current）排在技能组之前；技能组被 pin 后渲染到当前回答之后，模型请求以技能清单结尾，回答不再是最后一条消息。
- 修复：`_pinned_order` 改为技能/指令组 → 上一轮交换 → 当前输入（current 最后）。回归：
  `tests/agent_runtime/test_context_protection.py::test_active_skill_instructions_render_before_the_current_answer`。
- 曾试过改写 `execute` 描述（ask_user exactly once / any non-empty answer is final）并实测：仍复现，且重复发送同一任务时可能跳过确认，已回退；最终只保留上下文顺序修复。
- 修复后实测（最终代码）：
  - 全新会话自由文本“先不提交了，谢谢” → “好的，已经取消…”，Run `6db1a73e-1e61-470a-a23b-6444155643c0` `COMPLETED`，无再次 `ask_user`。
  - 全新会话“确认提交” → 直接 `execute` 任务，无二次确认，Run `1ad28e4b-6970-4308-a828-79aba12a4444` `COMPLETED`，后台结果与两个文件正常回投。

### W2：干净英文会话可以通过

- 新会话 `b4c9b441-...`，UI `en-US`，只发 `Reply with exactly: ENGLISH-OK`。
- 助手回复精确为 `ENGLISH-OK`，无中文。
- 结论：英文 locale 注入本身没有坏；长会话中英混排是历史上下文/模型镜像导致，属于提示词或上下文策略问题。

## 链路导出分析（Run 4928f779）

- 导出：`evidence/audit/run-4928f779.zip`（44 events，`x-export-complete: true`）；解压目录 `evidence/audit/run-4928f779/`，含 `report.md/json`、`events.csv`、`calls.csv`、`failures.csv`。
- 链路：02:40:49 用户任务 → 02:40:52 `ask_user` → 02:41:44 用户“取消” + `HUMAN_INPUT_RESOLVED` → 02:41:46 模型再次 `ask_user` → 03:06:19 用户再次“取消” → 03:06:24 模型第三次 `ask_user` → 03:40:53 `RUN_DEADLINE_EXCEEDED`。
- 第三次模型的 `reasoning_content` 原文关键段：
  “Note prior two cancellations — user cancelled confirmations. But this is a new request. Per rules I must ask_user before ASYNC execute... the rule 'confirm with ask_user before calling execute' for ASYNC is mandatory... I'll ask once more.”
  说明模型**看到了两次取消**，但把当前消息误当成“重复的新任务请求”，并让 ASYNC 强制确认规则压过了“已取消不得重复问”的规则。
- 结论：当时基于 reasoning 推断为“当前消息被当成新请求 + ASYNC 指令冲突”；最终实证是 resume 历史把技能加载组排到用户回答之后（见 W1），修复顺序后不再复现。模型能正确理解“取消”。

## 已有证据

- 既有 WebChat 报告：`unified-message-delivery-completion.e2e-report.webchat.md`
- 本轮新增：即时 CSV 卡片、`note2.txt` 两版本、目标列表、草稿确认、人工提问、09:10 NONE 任务中心/下载、15/30 秒等待与刷新重连、失败通知英文混排。
