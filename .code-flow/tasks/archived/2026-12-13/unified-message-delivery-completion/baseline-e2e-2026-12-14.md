# 消息与文件交付基线 — 2026-12-14 端到端执行记录

环境：本机 dev 栈（Console :8000 / Runtime :8001 / Worker :8002 / Gateway :8003 / Connector :8004）、真实 PostgreSQL/Redis、fake business platform :18080、企微 macOS 客户端。

执行方式：AppleScript + System Events + 剪贴板 + `screencapture`；未使用企微 API、密码或后台管理权限。数据库只读核对投递事实。

## 覆盖状态

| 场景 | 优先级 | 状态 | 证据/备注 |
|---|---|---|---|
| BL-DEL-01 单条结果只发一次 | P0 | 通过 | 02:20 定时日报后等待 2 分钟，仍只有 1 条正文 + 2 个文件，无重复；新 Skill 0.1.11 起不再生成 report.txt，历史卡片仍留在旧会话 |
| BL-DEL-02 重试/重启不重复 | P0 | 通过 | Gateway 重放同一 xlsx 交付键返回 `duplicate=true`；`touch` 重启 Runtime/Worker 后 delivery 行数仍为 6，无新增 |
| BL-DEL-03 发送前失败恢复 | P0 | 通过 | 回程代理返回 503 BOT_NOT_FOUND，P-01 进入 PENDING/NOT_SENT；恢复后第 5 次尝试 DELIVERED，只收到 1 套日报+xlsx |
| BL-DEL-04 未知不自动重发 | P0 | 通过（修复后） | 回程代理返回 delivered=false，CSV 只发 1 次；DB UNKNOWN、attempt=1，30 秒内无重发；修复前终态会再挂同一 CSV（见问题 2） |
| BL-DEL-05 部分成功不整条重放 | P0 | 部分 | 显式失败（2 成功/1 失败）通过；单文件 UNKNOWN 通过；正文成功+剩余附件取消组合未跑 |
| BL-DEL-06 取消/耗尽可见 | P0 | 通过（取消） | W1 修复后企微自由文本“先不提交了，谢谢”直接结束，Run `e15282ea...` `COMPLETED`，无再次确认；投递耗尽分支仍由单测/集成覆盖 |
| BL-DEL-10 即时任务+文件 | P0 | 通过 | 企微即时 CSV（172K）/WebChat CSV（1200 行）；本轮 ASYNC 确认路径另见 W1 复测 |
| BL-DEL-11 后台任务+文件 | P0 | 通过 | 企微 4 文件 + 汇总；WebChat 任务中心 4 文件；本轮 ASYNC 确认结果 1 条汇总 + 2 文件 |
| BL-DEL-12 定时 PUSH+文件 | P0 | 通过 | 企微 00:35 收到 CSV，DB DELIVERED |
| BL-DEL-13 定时 NONE | P0 | 通过 | WebChat 00:12 CSV 仅任务中心 |
| BL-DEL-20 企微文字+多附件 | P0 | 通过（主路径） | 批量结果 1 条汇总 + 4 个文件卡片；DB 同一 task_result 载荷含 4 附件 |
| BL-DEL-21 网页文件卡片/历史/版本 | P0 | 通过 | 卡片/下载/刷新/错版本、分页边界、旧版软删后 404 均已验证；见 `baseline-e2e-webchat-2026-12-14.md` 和 `evidence/webchat/13-pagination-boundary.txt` |
| BL-DEL-22 企微原气泡收尾 | P0 | 通过 | P-10 等待 15 秒后只回一条“STREAM-P-10 完成”，无重复进度气泡 |
| BL-DEL-23 原流断开后补发 | P0 | 通过（修复后） | 慢任务执行中重启 Connector，最终只收到一条 `STREAM-P-12 完成`；旧“执行中”气泡未残留 |
| BL-DEL-30 显式发文件 | P0 | 部分 | 显式重发 `report-华东.csv`、两版 `note2.txt` 通过；渠道只能直传/降级链接分支未跑 |
| BL-DEL-31 同名文件多版本 | P0 | 通过 | `note2.txt` 两张同名卡片 21B/43B 内容独立；旧版失效后 404、不返回新版，恢复后旧版仍 21B（见 BL-DEL-21 证据） |
| BL-DEL-32 目标列表 | P1 | 通过 | 回答“你的企业微信 / WECOM”，无内部 ID |
| BL-DEL-40 失败通知 | P0 | 通过 | 中文失败通知此前通过；平台 en-US 后英文 P-08 全英文（含确定性收尾）；英文 ASYNC 单目标失败任务也只回英文汇总。证据 `evidence/wecom/17-english-failure-p08.png`、`18-english-async-failed-batch.png` |
| BL-DEL-41 取消通知 | P0 | 通过 | 20 子任务批次取消后只收到一条“后台任务已取消”；DB 父任务 CANCELLED、outbox APPLIED、无附件 |
| BL-DEL-42 人工提问只一次 | P0 | 通过 | 正常回答和 `/stop` 取消此前通过；到期分支在 WebChat 同一 Runtime 验证：问题只出现一次、无提醒，Run `FAILED`/interrupt `CANCELLED`/`EXPIRED`，后续消息新开 Run。证据 `evidence/webchat/14-question-expiry.txt` |
| BL-DEL-43 草稿预览/确认/拒绝 | P1 | 通过（主路径） | 企微确认生效；日报正文 + xlsx；Skill 0.1.11 后无 report.txt |
| BL-DEL-44 任务中心/历史/导出 | P0 | 通过（主路径） | 成功/部分失败/失败/取消/静默样本、单文件状态、取消计数、下载、中英文、Console 任务详情导出均通过 |
| BL-DEL-45 概览失败数 | P1 | 通过 | Console 今日/7 天/30 天失败运行 0/12/79、失败任务 0/7/17、投递失败 0/12/35，与 API/DB 对账一致；UNKNOWN/DEGRADED/静默不计数，legacy 目标行 5 次尝试只计一次。证据 `evidence/audit/overview-failure-counts.txt` |
| BL-DEL-50 越权取件 | P0 | 部分（同租户越权/撤权通过） | 用户 B 读取 A 的会话/文件均 404；撤销 A 的 Agent 授权后 403，恢复后 200。跨租户由 gateway/console 测试覆盖；本单租户深部署无第二个可登录 WebChat 租户。证据 `evidence/webchat/15-permission-second-user.txt` |
| BL-DEL-51 下载时重启 Connector | P1 | 通过（验收自动测试） | 真实验收栈慢附件下载中 SIGKILL/重启 Connector：原批次回“本次附件未全部收到，未处理”、不建 Run；重发整批正常建 Run、附件可读、最终回复到达。修复了恢复批次早于新连接认证导致回执丢失的竞态。证据 `evidence/audit/17-bldel51-connector-restart.txt` |
| BL-DEL-52 升级后存量不重发 | P1 | 单侧通过（无旧副本） | 0068 旧 schema 直灌成功/失败/静默/待发/UNKNOWN（outbox/runtime）矩阵，真实迁移 0069 + cutover 两次：只移交明确未发一条、重复 apply 不增发、已送达/失败/未知/静默不重放；修复 FINAL_MESSAGES_SQL 重复计入 legacy CANCELLED 的读模型缺陷。无旧版本双跑对比。证据 `evidence/audit/18-bldel52-legacy-matrix.txt` |
| BL-DEL-53 发送中重启/迟到确认/双副本 | P0 | 通过（Connector 重启） | 慢任务执行中重启 Connector，终态 1 条 `DELIVERED`/attempt=1；迟到确认与双副本由 `test_message_delivery_recovery`、`test_delivery_stream` 覆盖 |

## 覆盖结论

- 通过（含主路径）：23 条（01/02/03/04/06/10/11/12/13/20/21/22/23/31/32/40/41/42/43/44/45/51/53）。
- 部分覆盖：3 条（05 正文成功+剩余附件取消未真机注入、30 降级链接/只能直传分支未真机跑、50 同租户越权/撤权通过但跨租户未手工建第二租户）。
- 阻塞/未手工执行：0 条；51 已由真实 Connector/Gateway/Runtime 验收自动测试通过；52 以旧 schema 混合存量单侧通过（无旧版本双跑对比）。
- 本轮修复涉及重复交付、取消循环、状态聚合、扇出、UNKNOWN/DEGRADED、旧气泡、日报 report.txt、导出文件名与任务中心展示；回归见任务文档。

## 环境恢复

- 测试用回程代理和临时 Runtime 已停止，Runtime/Connector 已恢复为 `--reload` 正常运行，8000-8004 全部 `200`。
- 平台 locale 已从 en-US 恢复 zh-CN。
- 测试创建的 02:20 一次性日报已结束；10:30 一次性任务和每天 09:00 日报已暂停，避免早晨自动推送。

## 本轮发现并修复

### 问题 1：新一轮 Run 会再次交付上一轮 Task 的附件

- 现象：P-01 日报请求触发 `ffbca0f2` Run，模型把上一轮批次的 4 个文件再次调用 `deliver_artifact`，企微收到重复的 `report-华东.*` / `report-华北.*`。
- 根因：
  1. `list_attachments(scope=task)` 只查父任务自身的 `artifact.task_id`，不包含直接子任务产物，BATCH 父任务返回 0 条；模型改用 `scope=agent`，拿到所有历史产物。
  2. `deliver_artifact` 的交付键是 `run:<run_id>:<artifact_id>`，跨 Run 不去重；模型看到迟到的 `BACKGROUND_RESULT` 后会再次交付。
- 修复：
  - `scope=task` 增加直接子任务（`task_scope_predicate`）。
  - `deliver_artifact` 对 Task 产物检查 `runtime.message_delivery`（同目标、载荷含该 artifact、状态 PENDING/DELIVERING/UNKNOWN/DELIVERED/DEGRADED）和站内 `ARTIFACT_CREATED` 发布事实；已交付默认不再发送。
  - 新增 `force=true`，只在用户明确要求重发时使用。
- 验证：
  - 新增回归 `test_task_scope_includes_direct_child_outputs`、`test_task_output_already_delivered_is_not_sent_again`。
  - 企微显式“再发一次”能带 force 成功发出 1 个文件。

## 问题 3：小文件被企微拒绝时只显示 CHANNEL_UNAVAILABLE / DELIVERY_FAILED

- 现象：3 字节 `tiny.txt` 被企微以 `40058 body.total_size 3 too small, required at least 5` 拒绝；Connector 记成通用 `connector_command_failed`，Agent 只看到 `CHANNEL_UNAVAILABLE` / `DELIVERY_FAILED`。
- 修复：
  - Connector 在发上传帧前检查企微最小 5 字节；SDK 的 40058 原文也只翻译成 `ARTIFACT_TOO_SMALL`，不再落成通道不可用。
  - Runtime `deliver_artifact` 收到该码时回“文件太小，当前渠道无法接收；请补充内容或换一个文件后再发”。
  - Worker 任务失败文案新增中英文 `artifact_too_small`。
- 验证：企微实测 3 字节 `tiny.txt` 回复“文件太小，当前渠道无法接收”，并给出补充/换文件/直接贴正文三个选项；不再出现 `CHANNEL_UNAVAILABLE`。
- 回归：`tests/gateway/test_wecom_outbound_upload.py` 12 passed、`test_export_delivery.py` + `test_delivery_messages.py` 16 passed。
- 截图：`evidence/wecom/09-too-small-fixed.png`。

## 问题 2：显式交付结果为 UNKNOWN 时，终态又补发同一附件

- 现象：P-04 的 CSV 在“投递状态未知”后仍出现 2 张相同卡片。
- 根因：`RunService._run_output_attachments` 只排除了已成功发布（`ARTIFACT_CREATED`）的产物；显式交付为 `UNKNOWN` 时没有发布事件，终态消息又把它作为附件发了一次。违反“未知不得自动重发”。
- 修复：`_run_output_attachments` 同时排除本 Run 已有显式 `runtime.message_delivery`（`kind=ARTIFACT`，状态 PENDING/DELIVERING/UNKNOWN/DELIVERED/DEGRADED）的产物。
- 验证：同一 unknown 故障重测，新 CSV 只出现 1 张卡片；DB 仍为 `UNKNOWN`、attempt=1。

## W1 企微复测（2026-12-14 14:07）

- 背景：WebChat 自由文本取消反复 `ask_user` 的根因在 `context.plan` 的 pinned 顺序（技能清单被排到用户回答之后）；本次用 macOS 真实企微客户端复测同一路径。
- 取消：发送 ASYNC 任务 Prompt，bot 问确认后用**自由文本**回复“先不提交了，谢谢”。
  - `HUMAN_INPUT_RESOLVED` `free_text=true`；下一次模型调用没有 `ask_user`；Run `e15282ea-abde-4432-b30c-d4ddf6237573` `COMPLETED`。
  - 终态 `message_delivery` 为 `TERMINAL` / `DELIVERED` / attempt=1，只投递一次到 `WECOM:df51...`。
  - 截图：`evidence/wecom/11-async-cancel-free-text.png`。
- 确认：再次发送同一 Prompt，bot 问确认后用自由文本回复“确认提交”（不选编号）。
  - 模型直接 `execute`，Run `3e8b8528-6a78-4d01-8ade-5fb5f02a9689` `COMPLETED`；任务 `18be0f97-f948-4b98-a9cb-5fb3c50e89f6`。
  - 企微收到 1 条“共 1 项：成功 1，失败 0，取消 0”汇总 + `report-区域1.csv`（96B）+ `report-区域1.json`（167B），无二次确认。
  - 截图：`evidence/wecom/10-async-confirm-question.png`、`evidence/wecom/12-async-confirm-result.png`。
- 观察：任务结果仍按已知的“两个 WECOM 目标”各投递一次（`WECOM:da4b...` 与 `WECOM:df51...`，各 attempt=1、`DELIVERED`），与 W1 无关，仍是待决策的多目标扇出。

## Batch 2 实测（2026-12-14）

- **A3 旧进度气泡/断流收尾（通过）**：企微发送 `用 execute 在 workspace 执行 sleep 20，然后只回复 STREAM-P-12 完成。`；执行中（约 4 秒）重启 Connector :8004，最终只收到一条 `STREAM-P-12 完成`，旧的“执行中”气泡未残留。
  - Run `c8ceec59-c25c-442a-82a2-9395605c83c8` `COMPLETED`，终态 `TERMINAL` / `DELIVERED` / attempt=1，`message_id=fe1dbbd6...`；无重复终态。
  - 证据：`evidence/wecom/15-connector-restart-terminal.png`。
- **BL-DEL-53 发送中重启（通过）**：同一次 Connector 重启覆盖“发送中重启”主路径；迟到确认/双副本由 `tests/agent_runtime/test_message_delivery_recovery.py`、`tests/gateway/test_delivery_stream.py`、`tests/message_delivery/test_delivery_integration.py` 覆盖（25 passed）。
- **RUN_SHUTDOWN 文案（补充修复）**：截图里的“执行过程中发生错误，已停止”是 Runtime 重载/重启中断 Run 的 generic 文案；已新增 `failure.RUN_SHUTDOWN`：“执行服务重启，本轮已中断”“不需要修改参数，请重试”。`tests/agent_core/test_agent_messages.py` 与 `test_failure_hints.py` 34 passed。
- **A2 UNKNOWN 文案（通过，真实注入）**：启动 `tests/acceptance/dfx/delivery_rewriter.py`（`REWRITE_FORCE_NOT_DELIVERED=1`，18090 → 真实 Gateway 8003），Runtime `IM_GATEWAY_URL` 指向代理；企微发送“写 `unknown-test.txt` 并发给我”。
  - 文件实际到达（代理原样转发上游），模型回复“发送状态暂时未知——系统会继续核实，既不能确认已送达，也不能说未送达；不会建议你重发”。
  - Run `9da9a892...` `COMPLETED`；`runtime.message_delivery` 的 `ARTIFACT` 与 `TERMINAL` 均为 `UNKNOWN`、attempt=1，30 秒内无自动重发；会话只有 1 张 `unknown-test.txt` 卡片。
  - 证据：`evidence/wecom/16-unknown-copy.png`。
  - 代理已停止，Runtime 已恢复 `IM_GATEWAY_URL=http://127.0.0.1:8003`。

## 已修复（2026-12-14 基线后五项）

- **企微多目标扇出**：立即任务结果只投创建时冻结的原目标，不再按 actor+agent 的全部 WECOM 身份扇出；`_identity_push_routes` 已删除。回归 `test_immediate_attachment_uses_only_the_original_target`。
- **旧进度气泡残留**：Task 结果投递携带来源 Run 的 `input_message_id`，Connector 可以收尾原回复流；回归 `test_immediate_task_result_keeps_source_run_message_id`。
- **UNKNOWN 文案**：改为“发送结果暂时未知；系统会继续核实，不要声称未送达或建议用户重发”，避免“未确认/可再发”与随后成功矛盾；回归 `test_deliver_artifact_reports_unconfirmed_and_keeps_the_artifact`。
- **日报重复 `report.txt`**：`daily-duty-report-mssp-local` 不再写 `report.txt`，只交正文 + xlsx；回归 `test_local_report_skill.py`。
- **导出 zip 文件名**：运行成功但存在失败节点时文件名使用 `partial`，不再带 `succeeded`；回归 `test_export_filename_status_marks_partial_when_succeeded_has_failures`。

五项 + 状态聚合修复合计回归 211 passed；`make lint`、`make typecheck` 通过。

### Batch 1 实测（2026-12-14）

- **A1 单目标扇出（通过）**：企微 `fluxion测试 BOT` 新任务 `3720328d...`（区域3）完成后，当前 Bot 收到 `report-区域3.csv/json`；`fluxion测试 02 BOT` 最新仍是 14:09 的 `report-区域1.json`，没有新文件。
  - `task.message_outbox` 只有 1 行，目标 `WECOM:df51...`；无 `WECOM:da4b...`。
  - `runtime.message_delivery` 只有 1 条 `TASK_RESULT`，`message_id=e654...` 等于来源 Run 的入站消息；状态 `DEGRADED`（TEXT `REPLY_REF_EXPIRED` 降级为主动发送，2 个附件 `DELIVERED`）。
  - 证据：`evidence/wecom/13-fanout-one-target.png`。
- **A1 附带发现并修复**：文本降级没有 `fallback_url` 时，`judge_response` 把整体误判成 `UNKNOWN`；已改为只有附件降级才要求取件链接。BL-DEL-40 复测又发现无 parts 的纯文本 DEGRADED 仍走了 `aggregated is None` 分支，补上该分支并加回归；`tests/message_delivery/test_receipts.py` 24 passed，修复后同一路径状态为 `DEGRADED`，不再谎报未知。
- **A4 日报无 `report.txt`（通过）**：真实执行 `daily-duty-report-mssp-local --company-id 1001 --date 2026-12-13 --no-wecom-push`，`SKILL_OUTPUT_DIR` 下只有 `安全事件及威胁实体封堵列表-20261213.xlsx`，无 `report.txt`；正文在 stdout。证据：`evidence/audit/daily-report-no-report-txt.txt`。
  - 发现真实任务仍用旧 Skill 包（当前产物 0.1.10 仍写 `report.txt`）；已重新打包并上传 0.1.11（当前产物切换为 `7c2c2c70...`），企微真实 Run `ece87f79-...` 只收到正文 + xlsx，`runtime.artifact` 仅有该 xlsx。证据：`evidence/wecom/14-report-no-report-txt.png`。
  - 部署提示：只改 `skills/` 源码不会更新已安装 Skill，必须重新上传/审批产物。
- **A5 导出文件名 `partial`（通过）**：Run `cbcbf426-919f-4f92-81e6-d0503ce9cc1f` 为 `COMPLETED` 且有失败工具节点；导出响应头 `x-export-filename: run-cbcbf426-919f-4f92-81e6-d0503ce9cc1f-partial.json`。证据：`evidence/audit/export-partial-headers.txt`。
- **BL-DEL-21/44**：本轮未跑，保留在 Batch 1 待执行项。

## 2026-12-15 补跑（BL-DEL-40/42/45/50）

- **BL-DEL-40 英文失败通知（通过）**：平台 locale 临时切到 en-US（revision 38，测后恢复 zh-CN revision 39）。企微发送 `Run uat-fail-retryable once and show me the failure notification in English.`，回复全英文，包含 `FAILED (exit code 1)`、`UAT_ALWAYS_FAIL`、`uat fail retryable`、`retryable=true` 和 stderr；确定性 `Additional note / Platform response / Next step` 也是英文。证据 `evidence/wecom/17-english-failure-p08.png`。
- **BL-DEL-40 英文 ASYNC 失败汇总（通过）**：`Use fake-platform-async-batch to generate a region1 report with offline=true, fail_targets=["区域1"], and send me the result.` 确认后收到英文汇总：`Background task completed: Background task / 1 items: 0 succeeded, 1 failed, 0 cancelled / Failed items: 1-区域1`；Task `3b4e8817-...` `COMPLETED`，`runtime.message_delivery` `TASK_RESULT`/`DEGRADED`/attempt=1（`REPLY_REF_EXPIRED` 主动发送），不再误记为 UNKNOWN。证据 `evidence/wecom/18-english-async-failed-batch.png`。
- **文本 DEGRADED 修复**：`judge_response` 只有 `attachment_degraded` 才要求 `fallback_url`，无 parts 的纯文本主动发送降级保持 DEGRADED；新增 `response(outcome="DEGRADED", error_code="REPLY_REF_EXPIRED") -> DEGRADED` 回归。
- **BL-DEL-42/45/50**：人工提问到期在 WebChat 同一 Runtime 验证；Console 概览失败数通过 UI/API/DB 对账；同租户越权与撤权取件在 WebChat 验证，跨租户由 automated gateway/console tests 覆盖。详见 `baseline-e2e-webchat-2026-12-14.md` 和对应 evidence 文件。
- **未执行**：51 需要真实企微慢入站附件下载中重启 Connector；52 需要旧版本升级副本。测试用企微客户端已切回真实账号，本轮不再向真实会话发送测试消息。

